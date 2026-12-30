use super::*;
fn timestamp<'p>(v: &Obj<'p>) -> PyResult<Obj<'p>> {
    if (!v.is_instance_of::<PyInt>() && !v.is_instance_of::<pyo3::types::PyFloat>())
        || v.is_instance_of::<PyBool>()
    {
        return Err(err("HA compressed state timestamp is invalid"));
    }
    let time = v.py().import("datetime")?;
    time.getattr("datetime")?
        .call_method1("fromtimestamp", (v, time.getattr("UTC")?))?
        .call_method0("isoformat")
}
fn allowed(value: &Obj<'_>, names: &[&str]) -> PyResult<bool> {
    if let Ok(d) = value.cast::<PyDict>() {
        return Ok(d.iter().all(|(k, _)| k.extract::<&str>().is_ok_and(|s| names.contains(&s))));
    }
    Ok(false)
}
// A decoded state contains only JSON. Detach mutable containers, while
// sharing immutable scalar objects and the fixed schema keys across reads.
fn detached_attributes<'p>(attrs: &Obj<'p>) -> PyResult<Map<'p>> {
    let source = attrs.cast::<PyDict>()?;
    let out = source.copy()?;
    for (key, value) in source.iter() {
        if value.is_instance_of::<PyDict>() || value.is_instance_of::<PyList>() {
            out.set_item(key, value.py().import("copy")?.call_method1("deepcopy", (value,))?)?;
        }
    }
    Ok(out)
}

// Only these domains contribute names or membership to _metadata().
fn affects_binding(id: &Obj<'_>) -> bool {
    id.extract::<&str>().is_ok_and(|s| s.starts_with("light.") || s.starts_with("switch."))
}

#[pyfunction]
fn ha_context_delta(ctx: &Obj<'_>, update: &Obj<'_>) -> PyResult<()> {
    let py = ctx.py();
    if !allowed(update, &["a", "c", "r"])? {
        return Err(err("HA entity delta is invalid"));
    }
    if !ctx.getattr("_initial")?.is_truthy()? {
        if update.contains("c")? || update.contains("r")? || !get(update, "a")?.is_instance_of::<PyDict>() {
            return Err(err("HA initial entity snapshot is incomplete"));
        }
        ctx.setattr("_states", PyDict::new(py))?;
    }
    let states = ctx.getattr("_states")?;
    if update.contains("a")? {
        for (id, compressed) in update.get_item("a")?.cast::<PyDict>()?.iter() {
            let attrs = field(&compressed, "a")?;
            let state = text(&compressed, "s")?;
            if !id.extract::<&str>().is_ok_and(|s| s.contains('.'))
                || state.is_none()
                || !attrs.is_instance_of::<PyDict>()
            {
                return Err(err("HA added entity is invalid"));
            }
            let changed = timestamp(&compressed.get_item("lc")?)?;
            let lu = get(&compressed, "lu")?;
            let updated = if lu.is_truthy()? { timestamp(&lu)? } else { changed.clone() };
            let row = PyDict::new(py);
            row.set_item(pyo3::intern!(py, "entity_id"), &id)?;
            row.set_item(pyo3::intern!(py, "state"), state)?;
            row.set_item(pyo3::intern!(py, "attributes"), detached_attributes(&attrs)?)?;
            row.set_item(pyo3::intern!(py, "last_changed"), changed)?;
            row.set_item(pyo3::intern!(py, "last_updated"), updated)?;
            states.set_item(&id, row)?;
            if affects_binding(&id) {
                ctx.setattr("_binding", py.None())?;
            }
        }
    }
    if update.contains("r")? {
        for id in update.get_item("r")?.try_iter()? {
            let id = id?;
            states.call_method1("pop", (&id, py.None()))?;
            if affects_binding(&id) {
                ctx.setattr("_binding", py.None())?;
            }
        }
    }
    if update.contains("c")? {
        for (id, change) in update.get_item("c")?.cast::<PyDict>()?.iter() {
            let row = states.call_method1("get", (&id,))?;
            if row.is_none() || !allowed(&change, &["+", "-"])? {
                return Err(err("HA delta references an unknown entity"));
            }
            let add = change.call_method1("get", ("+", PyDict::new(py)))?;
            let remove = change.call_method1("get", ("-", PyDict::new(py)))?;
            if !add.is_instance_of::<PyDict>() || !remove.is_instance_of::<PyDict>() {
                return Err(err("HA compressed entity change is invalid"));
            }
            if add.contains("s")? {
                let s = text(&add, "s")?;
                if s.is_none() {
                    return Err(err("HA changed state is invalid"));
                }
                row.set_item("state", s)?;
            }
            if add.contains("lc")? {
                let stamp = timestamp(&add.get_item("lc")?)?;
                row.set_item("last_changed", &stamp)?;
                row.set_item("last_updated", stamp)?;
            } else if add.contains("lu")? {
                row.set_item("last_updated", timestamp(&add.get_item("lu")?)?)?;
            }
            let diff = add.call_method1("get", ("a", PyDict::new(py)))?;
            let removed = remove.call_method1("get", ("a", PyList::empty(py)))?;
            if !diff.is_instance_of::<PyDict>() || !removed.is_instance_of::<PyList>() {
                return Err(err("HA attribute delta is invalid"));
            }
            if affects_binding(&id) {
                for k in ["friendly_name", "entity_id"] {
                    if diff.contains(k)? || removed.contains(k)? {
                        ctx.setattr("_binding", py.None())?;
                        break;
                    }
                }
            }
            let attrs = row.get_item("attributes")?;
            if diff.is_truthy()? {
                attrs.call_method1("update", (detached_attributes(&diff)?,))?;
            }
            for k in removed.try_iter()? {
                attrs.call_method1("pop", (k?, py.None()))?;
            }
        }
    }
    if states.len()? > 50000 {
        return Err(err("HA entity context exceeds its bound"));
    }
    ctx.setattr("_initial", true)
}

#[pyfunction]
fn ha_context_consume(ctx: &Obj<'_>, frame: &Obj<'_>) -> PyResult<()> {
    let py = ctx.py();
    let id = get(frame, "id")?;
    let kind = val(frame, "type")?;
    if kind == "pong" {
        let waiters = ctx.getattr("_waiters")?;
        if waiters.contains(&id)? {
            let waiter = waiters.call_method1("pop", (&id,))?;
            ctx.setattr("_last_pong", ctx.call_method0("_clock")?)?;
            if !waiter.is_none() {
                waiter.call_method0("set")?;
            }
        }
    } else if kind == "result" {
        let labels = ctx.getattr("_labels_request")?;
        let result = get(frame, "result")?;
        if !labels.is_none() && labels.eq(&id)? {
            ctx.setattr("_labels_request", py.None())?;
            if flag(frame, "success")? {
                if let Ok(resources) = field(&result, "resources")?.cast::<PyDict>() {
                    let labels = PyDict::new(py);
                    for (k, v) in resources.iter() {
                        let (Ok(key), Ok(name)) = (k.extract::<&str>(), v.extract::<&str>()) else {
                            continue;
                        };
                        let Some(code) = key
                            .strip_prefix("component.sensor.entity_component.")
                            .and_then(|s| s.strip_suffix(".name"))
                        else {
                            continue;
                        };
                        if !code.contains('.')
                            && (1..=48).contains(&name.chars().count())
                            && v.call_method1("replace", (" ", ""))?
                                .call_method1("replace", ("-", ""))?
                                .call_method0("isalpha")?
                                .is_truthy()?
                        {
                            labels.set_item(code, &v)?;
                        }
                    }
                    ctx.setattr("_labels", labels)?;
                }
            }
            return Ok(());
        }
        if !flag(frame, "success")? {
            return Err(fail("HA live context command was rejected"));
        }
        let pending = ctx.getattr("_pending")?;
        if id.extract::<usize>().is_ok_and(|v| (1..=6).contains(&v)) {
            ctx.getattr("_subscriptions")?.call_method1("add", (&id,))?;
        } else if pending.contains(&id)? {
            let key = pending.call_method1("pop", (&id,))?;
            let valid = if key.eq("account")? {
                result.is_instance_of::<PyDict>()
            } else {
                result.is_instance_of::<PyList>()
            };
            if !valid {
                return Err(err("HA live registry response is invalid"));
            }
            ctx.getattr("_registries")?.set_item(key, result)?;
            if !pending.is_truthy()? && ctx.getattr("_refresh_again")?.is_truthy()? {
                ctx.setattr("_refresh_again", false)?;
                ctx.call_method0("_refresh")?;
            }
        }
    } else if kind == "event" {
        match id.extract::<usize>() {
            Ok(2) => ha_context_delta(ctx, &get(frame, "event")?)?,
            Ok(3..=6) => {
                ctx.call_method0("_refresh")?;
            }
            _ => (),
        }
    }
    Ok(())
}
fn one<'p>(rows: Obj<'p>, key: &str, id: &Obj<'p>) -> PyResult<Obj<'p>> {
    let mut found = none(rows.py());
    for r in rows.try_iter()? {
        let r = r?;
        if r.is_instance_of::<PyDict>() && get(&r, key)?.eq(id)? {
            if !found.is_none() || get(&r, "disabled_by")?.is_truthy()? {
                return Ok(none(rows.py()));
            }
            found = r;
        }
    }
    Ok(found)
}
#[pyfunction]
fn ha_satellite_room<'p>(registry: &Obj<'p>, satellite: &Obj<'p>, device: &Obj<'p>) -> PyResult<Obj<'p>> {
    let e = one(registry.get_item("entities")?, "entity_id", satellite)?;
    let unit = one(registry.get_item("devices")?, "id", device)?;
    if !field(&e, "device_id")?.eq(device)? || !unit.is_truthy()? {
        return Ok(none(registry.py()));
    }
    let mut area = field(&e, "area_id")?;
    if !area.is_truthy()? {
        area = field(&unit, "area_id")?;
    }
    if !area.is_truthy()? {
        return Ok(none(registry.py()));
    }
    field(&one(registry.get_item("areas")?, "area_id", &area)?, "name")
}
#[pyfunction]
fn ha_catalog<'p>(states: &Map<'p>, domain: &Obj<'p>, labels: &Map<'p>) -> PyResult<Obj<'p>> {
    let py = states.py();
    let domains = if let Ok(items) = domain.cast::<PyTuple>() {
        items.iter().map(|v| v.extract::<String>()).collect::<PyResult<HashSet<_>>>()?
    } else {
        HashSet::from([domain.extract()?])
    };
    let translated = domain.eq("sensor")? && !labels.is_empty();
    let rows = PyList::empty(py);
    for (_, value) in states.iter() {
        let id = value.get_item(pyo3::intern!(py, "entity_id"))?;
        if !id.extract::<&str>()?.split_once('.').is_some_and(|(d, _)| domains.contains(d)) {
            continue;
        }
        let row = copy(&value)?;
        let key = pyo3::intern!(py, "attributes");
        let attrs = detached_attributes(&value.get_item(key)?)?;
        if translated {
            let kind = text(attrs.as_any(), "device_class")?;
            if let Some(label) = labels.get_item(kind)? {
                row.set_item(pyo3::intern!(py, "measurement_name"), label)?;
            }
        }
        row.set_item(key, attrs)?;
        rows.append(row)?;
    }
    Ok(rows.into_any())
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_context_delta, ha_context_consume, ha_satellite_room, ha_catalog)
}
