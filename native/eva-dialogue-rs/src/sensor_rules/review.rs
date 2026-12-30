//! Private draft and feedback selection. The host checks rights and fetches live data.
use super::*;
use pyo3::types::{PyBool, PyTuple};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    add!(
        m,
        sensor_draft_source,
        sensor_draft_context,
        sensor_feedback,
        sensor_failure
    );
    Ok(())
}

fn flag(value: &Obj<'_>, expected: bool) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyBool>() && value.is_truthy()? == expected)
}

#[pyfunction]
fn sensor_draft_source<'p>(jobs: &Obj<'p>, mandate: &Obj<'p>, signal: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = jobs.py();
    let mut latest: Option<Obj<'p>> = None;
    let mut stamp = String::new();
    for job in jobs.try_iter()? {
        let job = job?;
        if !flag(&get(&job, "result_available")?, true)?
            || !flag(&get(&job, "stop_requested")?, false)?
            || !flag(&get(&job, "recent_outcome")?, true)?
            || !matches!(
                get(&job, "state")?.extract::<&str>(),
                Ok("succeeded" | "verified")
            )
        {
            continue;
        }
        let time = get(&job, "completed_at")?
            .extract::<Option<String>>()?
            .unwrap_or_default();
        if latest.is_none() || time > stamp {
            latest = Some(job);
            stamp = time;
        }
    }
    let source = row!(py, "mandate_sha256" => mandate);
    if signal.is_instance_of::<PyTuple>() && signal.len()? == 3 {
        let changed = signal.get_item(0)?;
        let parse = py
            .import("datetime")?
            .getattr("datetime")?
            .getattr("fromisoformat")?;
        if stamp.is_empty() || parse.call1((&changed,))?.gt(parse.call1((&stamp,))?)? {
            source.set_item("family_sha256", signal.get_item(1)?)?;
            source.set_item("changed_at", changed)?;
            return Ok(source);
        }
    }
    if let Some(job) = latest {
        source.set_item("completed_spec_sha256", job.get_item("spec_sha256")?)?;
        source.set_item("completed_at", job.get_item("completed_at")?)?;
    } else {
        source.set_item("completed_spec_sha256", py.None())?;
        source.set_item("completed_at", py.None())?;
    }
    Ok(source)
}

#[pyfunction]
fn sensor_draft_context<'p>(context: &Obj<'p>, signal: &Obj<'p>, proof: &Obj<'p>) -> PyResult<Obj<'p>> {
    if signal.is_none()
        || signal.get_item(1)?.ne(proof)?
        || !context.is_truthy()?
        || !get(context, "available")?.is_truthy()?
    {
        return Ok(context.clone());
    }
    let py = context.py();
    let view = py.import("builtins")?.call_method1("dict", (context,))?;
    let sources = py
        .import("builtins")?
        .call_method1("list", (context.get_item("sources")?,))?;
    view.set_item("current_preparation", signal.get_item(2)?)?;
    view.set_item("sources", &sources)?;
    let encode = py
        .import("eva.contracts.canonical_json")?
        .getattr("canonical_json_bytes")?;
    while encode.call1((&view,))?.len()? > 4096 {
        if sources.len()? == 0 {
            return Ok(context.clone());
        }
        sources.call_method0("pop")?;
        view.set_item("truncated", true)?;
    }
    Ok(view)
}

#[pyfunction]
fn sensor_feedback<'p>(
    row: &Obj<'p>,
    principal: &Obj<'p>,
    application: &Obj<'p>,
) -> PyResult<Option<Map<'p>>> {
    let py = row.py();
    let error = || {
        PyValueError::new_err(if application.is_none() {
            "owner feedback trigger source differs"
        } else {
            "feedback source differs"
        })
    };
    if row.is_none() {
        return if application.is_none() {
            Ok(None)
        } else {
            Err(error())
        };
    }
    let payload = row.getattr("payload")?;
    let hash = hex(&row.getattr("payload_sha256")?)?;
    let data = payload.get_item("data")?;
    let intent = data.get_item("intent_id")?;
    if digest(&payload)?.ne(&hash)? || get(&data, "owner_principal_id")?.ne(principal)? {
        return Err(error());
    }
    if application.is_none() {
        let adopted = row.getattr("adoption")?;
        if digest(&adopted)?.ne(hex(&row.getattr("adoption_sha")?)?)?
            || get(&adopted.get_item("data")?, "intent_id")?.ne(&intent)?
        {
            return Err(error());
        }
        return Ok(Some(row!(py, "intent_id" => intent, "feedback_sha256" => hash)));
    }
    if intent.ne(application.get_item("intent_id")?)? || hash.ne(application.get_item("feedback_sha256")?)? {
        return Err(error());
    }
    Ok(Some(
        row!(py, "intent_id" => intent, "owner_feedback_sha256" => hash,
        "owner_feedback" => get(&data, "feedback")?),
    ))
}

fn measured(usage: &Obj<'_>) -> PyResult<bool> {
    if !usage.is_instance(
        &usage
            .py()
            .import("eva.application.conversation")?
            .getattr("ConversationModelUsage")?,
    )? || usage.getattr("measurement")?.ne("measured")?
    {
        return Ok(false);
    }
    for field in ["model_attempts", "tool_calls", "input_tokens", "output_tokens"] {
        let n = usage.getattr(field)?;
        if !n.is_exact_instance_of::<PyInt>() || n.lt(i32::from(field == "model_attempts"))? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn validation_code(code: &str) -> bool {
    (1..=64).contains(&code.len())
        && code.as_bytes()[0].is_ascii_lowercase()
        && code
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
}

// Keep exception text out of every event. An invalid measured decision and an
// uncertain provider result both prohibit replay but carry different evidence.
#[pyfunction]
fn sensor_failure<'p>(
    claim: &Obj<'p>,
    error: &Obj<'p>,
    fingerprint: &Obj<'p>,
    started: bool,
    uncertain: bool,
) -> PyResult<Option<Map<'p>>> {
    let py = claim.py();
    let usage = error.getattr_opt("model_usage")?;
    let rejected = !uncertain
        && error
            .getattr_opt("validation_failure_stage")?
            .is_some_and(|s| s.eq("sensory_decision").unwrap_or(false))
        && match &usage {
            Some(u) => measured(u)?,
            None => false,
        };
    if !rejected && !uncertain && !started {
        return Ok(None);
    }
    let data = row!(py, "source_event_id" => claim.getattr("event")?.getattr("source_event_id")?,
        "failure_type" => error.get_type().getattr("__name__")?, "failure_fingerprint" => fingerprint);
    if let Some(usage) = usage.filter(|_| rejected) {
        let code = error
            .getattr_opt("validation_failure_code")?
            .and_then(|v| v.extract::<String>().ok())
            .filter(|s| validation_code(s))
            .unwrap_or_else(|| "invalid_decision".to_owned());
        data.set_item("reason", "measured_sensory_response_rejected")?;
        data.set_item("usage", usage.call_method0("to_wire")?)?;
        data.set_item("validation_failure_stage", "sensory_decision")?;
        data.set_item("validation_failure_code", code)?;
        for name in ["decision_valid", "effects_applied", "automatic_retry"] {
            data.set_item(name, false)?;
        }
    } else {
        data.set_item("reason", "autonomous_provider_usage_unverified")?;
        data.set_item("usage", py.None())?;
        data.set_item("provider_usage_error", uncertain)?;
        if let Some(status) = error.getattr_opt("failure_http_status_code")? {
            if status.is_exact_instance_of::<PyInt>() && status.ge(100)? && status.le(599)? {
                data.set_item("failure_http_status_code", status)?;
            }
        }
    }
    Ok(Some(data))
}
