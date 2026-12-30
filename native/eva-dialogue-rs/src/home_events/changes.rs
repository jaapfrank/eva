//! Verify each device against the merged requested properties. Sending and
//! reading are separate phases. Any uncertain write gets a read, never a retry.
use super::*;
use pyo3::exceptions::{PyException, PyOSError};
use pyo3::types::PyFloat;
fn near(attrs: &Obj<'_>, key: &str, target: &Obj<'_>, factor: f64, tolerance: f64) -> PyResult<bool> {
    let value = field(attrs, key)?;
    if !value.is_exact_instance_of::<PyFloat>() && !value.is_exact_instance_of::<PyInt>() {
        return Ok(false);
    }
    Ok((value.extract::<f64>()? - target.extract::<f64>()? * factor).abs() <= tolerance)
}
#[pyfunction]
fn ha_climate_readback(source: &Obj<'_>, attrs: &Obj<'_>, sent: f64) -> PyResult<(bool, Option<f64>)> {
    // The local voice route historically allows a quarter-degree Celsius tolerance.
    climate_readback(source, attrs, sent, 0.25)
}
fn climate_readback(source: &Obj<'_>, attrs: &Obj<'_>, sent: f64, tolerance_c: f64) -> PyResult<(bool, Option<f64>)> {
    use super::controls::fahrenheit;
    let Some(sent_f) = fahrenheit(source)? else { return Ok((false, None)) };
    let Some(read_f) = fahrenheit(attrs)? else { return Ok((false, None)) };
    if sent_f && !attrs.contains("temperature_unit")? && !attrs.contains("unit_of_measurement")? {
        return Ok((false, None));
    }
    let expected = match (sent_f, read_f) {
        (true, false) => (sent - 32.0) / 1.8,
        (false, true) => (sent * 18.0 + 320.0) / 10.0,
        _ => sent,
    };
    let actual = field(attrs, "temperature")?;
    if !actual.is_exact_instance_of::<PyFloat>() && !actual.is_exact_instance_of::<PyInt>() {
        return Ok((false, None));
    }
    let actual = actual.extract::<f64>()?;
    if !actual.is_finite() || !expected.is_finite() {
        return Ok((false, None));
    }
    let degrees = Some(if read_f { (actual - 32.0) / 1.8 } else { actual });
    let tolerance = if read_f || sent_f { 0.01 } else { tolerance_c };
    if (actual - expected).abs() <= tolerance {
        return Ok((true, degrees));
    }
    // A precise setpoint must not be confirmed by an unchanged nearby integer.
    if !read_f || actual != expected.round() {
        return Ok((false, degrees));
    }
    for state in [source, attrs] {
        if state.contains("target_temp_step")? {
            let step = field(state, "target_temp_step")?;
            if step.is_instance_of::<PyBool>() || step.extract::<f64>().ok() != Some(1.0) {
                return Ok((false, degrees));
            }
        }
    }
    Ok((true, degrees))
}
fn changed(old: &Obj<'_>, new: &Obj<'_>) -> PyResult<bool> {
    if !new.is_truthy()? || new.eq("unknown")? || new.eq("unavailable")? || new.eq(old)? {
        return Ok(false);
    }
    let parse = new.py().import("datetime")?.getattr("datetime")?.getattr("fromisoformat")?;
    let Ok(current) = parse.call1((new,)) else { return Ok(false) };
    if current.getattr("tzinfo")?.is_none() {
        return Ok(false);
    }
    if !old.is_truthy()? || old.eq("unknown")? {
        return Ok(true);
    }
    Ok(parse.call1((old,)).and_then(|v| current.gt(v)).unwrap_or(false))
}
#[pyfunction]
fn ha_change_matches(before: &Obj<'_>, after: &Obj<'_>, service: &str, body: &Obj<'_>) -> PyResult<bool> {
    let state = val(after, "state")?;
    if matches!(state.as_str(), "" | "unknown" | "unavailable") {
        return Ok(false);
    }
    let attrs = get(after, "attributes")?;
    let was = get(before, "state")?;
    match val(before, "entity_id")?.split('.').next().unwrap_or_default() {
        "scene" => return changed(&was, &get(after, "state")?),
        "automation" if service == "trigger" => {
            return changed(
                &field(&get(before, "attributes")?, "last_triggered")?,
                &field(&attrs, "last_triggered")?,
            )
        }
        "climate" => {
            return Ok((!body.contains("hvac_mode")? || get(body, "hvac_mode")?.eq(state)?)
                && (!body.contains("temperature")?
                    || climate_readback(&get(before, "attributes")?, &attrs,
                                        body.get_item("temperature")?.extract()?, 0.01)?.0))
        }
        "media_player" => {
            return Ok(match service {
                "volume_set" => near(&attrs, "volume_level", &body.get_item("volume_level")?, 1., 0.01)?,
                "turn_on" => matches!(state.as_str(), "on" | "playing" | "paused" | "idle" | "buffering"),
                "media_play" => state == "playing",
                "media_pause" => state == "paused",
                "media_stop" => state == "idle",
                "turn_off" => state == "off",
                _ => false,
            })
        }
        _ => {}
    }
    let desired = match service {
        "turn_on" => "on",
        "turn_off" => "off",
        "toggle" if was.eq("on")? => "off",
        "toggle" if was.eq("off")? => "on",
        _ => return Ok(false),
    };
    Ok(state == desired
        && (!body.contains("brightness_pct")?
            || near(&attrs, "brightness", &body.get_item("brightness_pct")?, 2.55, 2.55)?)
        && (!body.contains("color_temp_kelvin")?
            || near(&attrs, "color_temp_kelvin", &body.get_item("color_temp_kelvin")?, 1., 25.)?)
        && (!body.contains("rgb_color")? || field(&attrs, "rgb_color")?.eq(body.get_item("rgb_color")?)?))
}
#[pyfunction]
fn ha_verify_changes<'p>(
    provider: &Obj<'p>,
    call: &Obj<'p>,
    targets: &Obj<'p>,
    commands: &Obj<'p>,
    summary: &Obj<'p>,
    field_name: &str,
    extra: &Map<'p>,
) -> PyResult<Obj<'p>> {
    let py = provider.py();
    let module = py.import("eva.providers.home_effects")?;
    let cancel = module.getattr("check_cancellation")?;
    let operation = call.getattr("arguments")?.get_item("operation")?;
    let invalid = || conflict(py, "The requested effect has no unambiguous target set");
    let mut ids = Vec::new();
    let mut before = HashMap::new();
    for row in targets.try_iter()? {
        let row = row?;
        let key: String = row.get_item("entity_id")?.extract()?;
        if before.insert(key.clone(), row).is_some() {
            return Err(invalid());
        }
        ids.push(key)
    }
    let mut expected = HashMap::<String, (String, Map)>::new();
    let commands = commands.extract::<Vec<(String, Map)>>()?;
    for (path, body) in &commands {
        let members = body.as_any().get_item("entity_id")?;
        let keys = if members.is_instance_of::<PyString>() {
            vec![members.extract::<String>()?]
        } else {
            members.extract::<Vec<String>>()?
        };
        for id in keys {
            if !before.contains_key(&id) {
                return Err(invalid());
            }
            let entry = expected.entry(id).or_insert_with(|| (String::new(), PyDict::new(py)));
            entry.0 = path.rsplit('/').next().unwrap_or_default().into();
            entry.1.call_method1("update", (body,))?;
        }
    }
    if ids.is_empty() || expected.len() != ids.len() {
        return Err(invalid());
    }
    let fatal = |e: &PyErr| -> PyResult<bool> {
        Ok(!e.is_instance_of::<PyException>(py)
            || e.is_instance(py, &module.getattr("WorkInterrupted")?)
            || e.is_instance(py, &module.getattr("ConversationConflict")?))
    };
    let auth = |e: &PyErr| -> PyResult<bool> {
        Ok(e.is_instance(py, &module.getattr("HTTPError")?)
            && matches!(e.value(py).getattr("code")?.extract::<i64>()?, 401 | 403))
    };
    let unconfirmed = || module.call_method1("unconfirmed", (call, &operation, ids.len()));
    for (path, body) in commands {
        cancel.call0()?;
        if let Err(e) = provider.call_method1("_ha_request", ("POST", path, body)) {
            if fatal(&e)? {
                return Err(e);
            }
            if auth(&e)? {
                return unconfirmed();
            }
            break;
        }
    }
    let verify = || -> PyResult<Obj<'p>> {
        let mut checked = HashMap::new();
        for bulk in [ids.len() > 1, ids.len() == 1] {
            cancel.call0()?;
            let mut rows = HashMap::new();
            if bulk {
                match provider.call_method0("_fetch_states") {
                    Ok(batch) => {
                        for row in batch.try_iter()? {
                            let row = row?;
                            let key = val(&row, "entity_id")?;
                            if before.contains_key(&key) {
                                rows.insert(key, row);
                            }
                        }
                    }
                    Err(e)
                        if !fatal(&e)?
                            && !auth(&e)?
                            && (e.is_instance_of::<PyOSError>(py)
                                || e.is_instance_of::<PyValueError>(py)
                                || e.is_instance_of::<PyRuntimeError>(py)) =>
                    {
                        continue
                    }
                    Err(e) => return Err(e),
                }
            }
            for key in &ids {
                if checked.contains_key(key) {
                    continue;
                }
                let row = if bulk {
                    let Some(row) = rows.remove(key) else { continue };
                    row
                } else {
                    cancel.call0()?;
                    provider.call_method1("_fetch_entity_state", (key,))?
                };
                if val(&row, "entity_id")? != *key
                    || row.contains("attributes")? && !get(&row, "attributes")?.is_instance_of::<PyDict>()
                {
                    continue;
                }
                let (service, body) = &expected[key];
                if ha_change_matches(&before[key], &row, service, body.as_any())? {
                    checked.insert(key.clone(), row);
                }
            }
            if checked.len() == ids.len() {
                let values = PyList::empty(py);
                for key in &ids {
                    values.append(summary.call1((&checked[key],))?)?
                }
                let output = row!(py,"status"=>"verified","operation"=>&operation);
                output.set_item(
                    field_name,
                    if field_name == "entities" { values.into_any() } else { values.get_item(0)? },
                )?;
                output.call_method1("update", (extra,))?;
                return module.call_method1("ConversationActionReceipt", (call, output));
            }
        }
        unconfirmed()
    };
    match verify() {
        Err(e) if !fatal(&e)? => unconfirmed(),
        result => result,
    }
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_change_matches, ha_climate_readback, ha_verify_changes)
}
