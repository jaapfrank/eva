//! Stateless timer input and output rules. The host supplies the fresh roster,
//! timezone database, delivery ledger and transactional store.
use super::*;
use pyo3::types::PyFloat;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        cronjob_trigger,
        cronjob_match,
        cronjob_add,
        cronjob_payload,
        cronjob_reschedule,
        cronjob_target,
        cronjob_caller
    )
}

fn conflict(py: Python<'_>, message: &str) -> PyErr {
    match py
        .import("eva.application.conversation")
        .and_then(|module| module.getattr("ConversationConflict"))
    {
        Ok(class) => custom(&class, message),
        Err(error) => error,
    }
}

fn clean(value: &Obj<'_>) -> PyResult<String> {
    value.str()?.call_method0("strip")?.extract()
}

fn label(row: &Obj<'_>, key: &str, fallback: &str) -> PyResult<String> {
    let v = get(row, key)?;
    if v.is_truthy()? {
        clean(&v)
    } else {
        Ok(fallback.to_owned())
    }
}

#[pyfunction]
fn cronjob_caller(members: &Obj<'_>, principal: &str) -> PyResult<(String, String)> {
    let py = members.py();
    if !members.is_truthy()? {
        return Err(conflict(py, "PersonDirectory is niet geconfigureerd"));
    }
    for member in members.try_iter()? {
        let member = member?;
        if label(&member, "principal_id", "")? == principal {
            if !get(&member, "status")?.eq("active")? {
                return Err(conflict(py, "Deze koppeling is gepauzeerd door het gezinshoofd"));
            }
            // Never trim a role into a more privileged role.
            let role = get(&member, "role")?;
            let role = if role.is_truthy()? {
                role.str()?.to_string()
            } else {
                "gast".to_owned()
            };
            return Ok((role, principal.to_owned()));
        }
    }
    Err(conflict(py, "Onbekende gebruiker in PersonDirectory"))
}

#[pyfunction]
fn cronjob_target(members: &Obj<'_>, target: &str) -> PyResult<String> {
    let py = members.py();
    let needle = target
        .into_pyobject(py)?
        .call_method0("strip")?
        .call_method0("lower")?
        .extract::<String>()?;
    let mut matched = None;
    for member in members.try_iter()? {
        let member = member?;
        if !get(&member, "status")?.eq("active")? || !get(&member, "principal_id")?.is_truthy()? {
            continue;
        }
        for key in ["display_name", "member_id", "principal_id"] {
            if label(&member, key, "")?.to_lowercase() == needle {
                if matched.is_some() {
                    return Err(conflict(py, "Meer dan één actief gezinslid heeft deze naam"));
                }
                matched = Some(label(&member, "principal_id", "")?);
                break;
            }
        }
    }
    matched.ok_or_else(|| conflict(py, &format!("Onbekend actief gezinslid voor trigger: {target}")))
}

#[pyfunction]
fn cronjob_trigger<'p>(row: &Obj<'p>, outcome: &Obj<'p>) -> PyResult<Dict<'p>> {
    let out = PyDict::new(row.py());
    for key in [
        "trigger_id",
        "principal_id",
        "name",
        "trigger_kind",
        "execution_mode",
        "status",
        "timezone_name",
        "cron_expr",
    ] {
        out.set_item(key, row.getattr(key)?)?;
    }
    let timestamp = |key: &str| -> PyResult<Obj<'p>> {
        let value = row.getattr(key)?;
        if value.is_none() {
            Ok(value)
        } else {
            value.call_method0("isoformat")
        }
    };
    out.set_item("fire_at", timestamp("fire_at")?)?;
    out.set_item("fire_count", row.getattr("fire_count")?)?;
    out.set_item("last_outcome", outcome)?;
    let config = row.getattr("match_config")?;
    if config.contains("_condition")? {
        out.set_item(
            "last_condition",
            first(&config.get_item("_condition")?, &["status", "checked_at"])?,
        )?;
    }
    out.set_item("last_fired_at", timestamp("last_fired_at")?)?;
    Ok(out)
}

#[pyfunction]
fn cronjob_match<'p>(raw: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = raw.py();
    let cleaned = PyDict::new(py);
    if raw.is_none() {
        return Ok(cleaned);
    }
    let config = raw
        .cast::<PyDict>()
        .map_err(|_| conflict(py, "match_config moet een JSON-object zijn"))?;
    for (key, value) in config.iter() {
        if key.is_instance_of::<PyString>() && !key.call_method1("startswith", ("_",))?.is_truthy()? {
            cleaned.set_item(key, value)?;
        }
    }
    // Preserve the host's byte budget, including UTF-8 width and JSON separators.
    let encoded = py
        .import("json")?
        .call_method("dumps", (&cleaned,), Some(&fields!(py,"ensure_ascii"=>false)))
        .and_then(|s| s.call_method1("encode", ("utf-8",)))
        .map_err(|cause| {
            if !cause.is_instance_of::<PyValueError>(py) && !cause.is_instance_of::<pyo3::exceptions::PyTypeError>(py) {
                return cause;
            }
            let error = conflict(py, "match_config is niet geldig serialiseerbaar");
            error.set_cause(py, Some(cause));
            error
        })?;
    if encoded.len()? > 2048 {
        return Err(conflict(py, "match_config is te groot"));
    }
    if let Some(value) = cleaned.get_item("for_seconds")? {
        if value.is_instance_of::<PyBool>()
            || !(value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>())
            || !value.ge(0)?
            || !value.le(86_400)?
        {
            return Err(conflict(py, "for_seconds moet tussen 0 en 86400 seconden liggen"));
        }
    }
    if let Some(value) = cleaned.get_item("lead_minutes")? {
        if value.is_instance_of::<PyBool>() || !value.is_instance_of::<PyInt>() || !value.ge(1)? || !value.le(1440)? {
            return Err(conflict(py, "lead_minutes moet tussen 1 en 1440 minuten liggen"));
        }
    }
    Ok(cleaned)
}

#[pyfunction]
fn cronjob_add(
    args: &Obj<'_>,
    role: &str,
    agent_available: bool,
    kinds: &Obj<'_>,
    modes: &Obj<'_>,
) -> PyResult<Option<(String, String, String, String)>> {
    let py = args.py();
    let kind = label(args, "trigger_kind", "one_shot")?.to_lowercase();
    if !kinds.contains(&kind)? {
        return Err(conflict(py, &format!("Ongeldig trigger_kind: {kind}")));
    }
    if role == "familie_extern" && !matches!(kind.as_str(), "cron" | "one_shot" | "calendar" | "webhook") {
        return Err(conflict(
            py,
            "Familie op afstand kan alleen tijd-, agenda- of webhook-triggers instellen",
        ));
    }
    let mode = label(args, "execution_mode", "deterministic")?.to_lowercase();
    if !modes.contains(&mode)? {
        return Err(conflict(py, &format!("Ongeldig execution_mode: {mode}")));
    }
    if (mode == "agent" && !agent_available) || (mode == "deterministic" && get(args, "prompt")?.is_truthy()?) {
        return Ok(None);
    }
    let requested = get(args, "name")?;
    let name = if requested.is_truthy()? {
        clean(&requested)?
    } else {
        label(args, "message", "")?
    };
    if name.is_empty() {
        return Err(conflict(py, "Naam of bericht is verplicht voor een nieuwe trigger"));
    }
    Ok(Some((
        kind,
        mode,
        name.chars().take(160).collect(),
        label(args, "timezone_name", "")?,
    )))
}

#[pyfunction]
fn cronjob_payload<'p>(args: &Obj<'p>, name: &str, maximum: i64) -> PyResult<Dict<'p>> {
    let py = args.py();
    let value = args.call_method1("get", ("max_tokens", maximum))?;
    if value.is_instance_of::<PyBool>() || !value.is_instance_of::<PyInt>() {
        return Err(conflict(py, "max_tokens moet een geheel getal zijn"));
    }
    let tokens = if value.lt(32)? {
        32
    } else if value.gt(maximum)? {
        maximum
    } else {
        value.extract()?
    };
    let raw = get(args, "message")?;
    let message = if raw.is_truthy()? {
        clean(&raw)?
    } else {
        name.trim().to_owned()
    };
    let message: String = message.chars().take(800).collect();
    let payload = fields!(py,"message"=>message,"max_tokens"=>tokens);
    let prompt = get(args, "prompt")?;
    if prompt.is_truthy()? {
        payload.set_item("prompt", clean(&prompt)?.chars().take(800).collect::<String>())?;
    }
    Ok(payload)
}

#[pyfunction]
fn cronjob_reschedule(trigger: &Obj<'_>, args: &Dict<'_>) -> PyResult<(bool, String, String)> {
    let py = trigger.py();
    let kind = trigger.getattr("trigger_kind")?;
    let recurring = kind.eq("cron")?;
    let status = trigger.getattr("status")?;
    if !(recurring || kind.eq("one_shot")?) || !(status.eq("active")? || status.eq("paused")?) {
        return Err(conflict(
            py,
            "Alleen een actieve of gepauzeerde tijdherinnering kan worden verplaatst",
        ));
    }
    let config = trigger.getattr("match_config")?;
    if config.contains("_fires")? {
        for fire in config.get_item("_fires")?.try_iter()? {
            let state = fire?.get_item("state")?;
            if state.eq("claimed")? || state.eq("executing")? || state.eq("executed")? {
                return Err(conflict(
                    py,
                    "De herinnering wordt al verwerkt. Controleer eerst de aflevering.",
                ));
            }
        }
    }
    let field = if recurring { "cron_expr" } else { "fire_at" };
    let invalid = || {
        conflict(
            py,
            &format!("Geef alleen trigger_id, {field} en eventueel timezone_name op"),
        )
    };
    for (key, value) in args.iter() {
        if !value.is_none()
            && !["action", "trigger_id", "timezone_name", field].contains(&key.extract::<&str>().unwrap_or(""))
        {
            return Err(invalid());
        }
    }
    let raw = get(args.as_any(), field)?;
    let zone = get(args.as_any(), "timezone_name")?;
    let zone = if zone.is_none() {
        trigger.getattr("timezone_name")?
    } else {
        zone
    };
    if !valid_text(&raw, if recurring { 100 } else { 64 })? || !valid_text(&zone, 64)? {
        return Err(invalid());
    }
    Ok((recurring, clean(&raw)?, clean(&zone)?))
}
