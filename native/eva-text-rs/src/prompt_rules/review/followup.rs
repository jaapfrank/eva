//! A private review may see only the bound exchanges or bounded family context.
//! Never reuse a previous grant, contact schedule or clock across reviews.
use super::*;
use pyo3::exceptions::{PyKeyError, PyTypeError};
use pyo3::types::{PySlice, PyTuple};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(review_clock_context, m)?)?;
    m.add_function(wrap_pyfunction!(review_followup_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(review_prepare_followup, m)?)?;
    m.add_function(wrap_pyfunction!(review_prepare_family, m)?)
}

fn timestamp<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import("eva.contracts.timestamps")?.call_method1("parse_utc_timestamp", (value,))
}

fn local_time<'p>(context: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    let zone = context.py().import("eva.application.cron_schedule")?.call_method0("configured_timezone")?;
    let now = timestamp(&context.get_item("as_of")?)?;
    let local = now.call_method1("astimezone", (&zone,))?;
    Ok((zone, now, local))
}

#[pyfunction]
fn review_clock_context<'p>(context: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = context.py();
    let (zone, now, local) = local_time(context)?;
    let quiet = py.import("eva.application.calm_escalation")?
        .call_method1("default_attention_policy", (zone.getattr("key")?,))?.getattr("quiet_start")?;
    let fields = PyDict::new(py);
    fields.set_item("hour", quiet.getattr("hour")?)?;
    fields.set_item("minute", quiet.getattr("minute")?)?;
    fields.set_item("second", 0)?;
    fields.set_item("microsecond", 0)?;
    let end = local.call_method("replace", (), Some(&fields))?
        .call_method1("astimezone", (now.getattr("tzinfo")?,))?;
    let deadline = if context.contains("family_moment")? {
        timestamp(&context.get_item("family_moment")?.get_item("review_until")?)?
    } else {
        let source = context.get_item("sources")?.get_item(0)?;
        let at = timestamp(&source.get_item("occurred_at")?)?;
        let six_hours = py.import("datetime")?.call_method1("timedelta", (0, 6 * 3600))?;
        at.call_method1("__add__", (six_hours,))?
    };
    Ok((local, if deadline.le(&end)? { deadline } else { end }))
}

fn within_window(context: &Obj<'_>, choice: &Obj<'_>) -> PyResult<bool> {
    let (now, until) = review_clock_context(context)?;
    let at = context.py().import("eva.application.resident_attention")?
        .getattr("NextAttention")?.call_method1("from_payload", (choice,))?.getattr("at")?;
    Ok(now.lt(&at)? && at.lt(&until)?)
}

#[pyfunction]
fn review_followup_allowed(args: &Obj<'_>, contact: bool, context: &Obj<'_>, revisit: bool) -> PyResult<bool> {
    if !get(args, "initiative")?.is_none() || !get(args, "feedback_application")?.is_none() {
        return Ok(false);
    }
    if context.is_truthy()? {
        let moment = context.call_method1("get", ("family_moment", PyDict::new(context.py())))?;
        if yes(&get(&moment, "asked_later")?) && !revisit && !args.get_item("disposition")?.eq("silence")? {
            return Ok(false);
        }
    }
    let choice = get(args, "next_attention")?;
    if !choice.is_none() {
        if !contact || revisit || !context.is_truthy()? || !args.get_item("disposition")?.eq("silence")?
            || !choice.is_instance_of::<PyDict>() || !get(&choice, "source_event_id")?.is_none()
        {
            return Ok(false);
        }
        let py = context.py();
        match within_window(context, &choice) {
            Ok(false) => return Ok(false),
            Ok(true) => (),
            Err(err) if err.is_instance_of::<PyValueError>(py) || err.is_instance_of::<PyKeyError>(py)
                || err.is_instance_of::<PyTypeError>(py) => return Ok(false),
            Err(err) => return Err(err),
        }
    }
    response_allowed(args, contact, true)
}

fn set_body(body: &Obj<'_>, data: &Bound<'_, PyDict>, instructions: String) -> PyResult<()> {
    let py = body.py();
    let item = PyDict::new(py);
    item.set_item("role", "user")?;
    item.set_item("type", "message")?;
    item.set_item("content", encoded(data.as_any(), false)?)?;
    body.set_item("input", PyList::new(py, [item])?)?;
    body.set_item("instructions", instructions)
}

fn stamp(time: &Obj<'_>) -> PyResult<String> {
    time.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?.extract()
}

#[pyfunction]
fn review_prepare_followup(
    body: &Obj<'_>, name: &str, character: &str, contact: bool, context: &Obj<'_>, revisit: bool,
) -> PyResult<()> {
    if !context.is_truthy()? || !yes(&get(context, "available")?)
        || !no(&get(context, "is_execution_permission")?) || context.contains("family_moment")?
        || !(1..=3).contains(&context.call_method1("get", ("sources", PyTuple::empty(context.py())))?.len()?)
    {
        return Err(PyValueError::new_err("A private follow-up requires exactly one current exchange"));
    }
    let (local, until) = review_clock_context(context)?;
    let data = PyDict::new(body.py());
    data.set_item("as_of", context.get_item("as_of")?)?;
    data.set_item("local_now", local.call_method0("isoformat")?)?;
    data.set_item("review_until", stamp(&until)?)?;
    let earlier = PyList::empty(body.py());
    let sources = context.get_item("sources")?;
    for (i, source) in sources.try_iter()?.enumerate() {
        let source = source?;
        if !get(&source, "reply_text")?.is_truthy()? {
            return Err(PyValueError::new_err("A private follow-up needs a retained reply"));
        }
        if sources.len()? > 1 && (!no(&get(&source, "truncated")?)
            || !get(&source, "reply_classification")?.eq("unconfirmed_model_output_not_delivery_proof")?
            || (i > 0 && source.get_item("occurred_at")?.ge(sources.get_item(i-1)?.get_item("occurred_at")?)?))
        {
            return Err(PyValueError::new_err("A private follow-up needs ordered, complete owner turns"));
        }
        let exchange = PyDict::new(body.py());
        for key in ["reply_text", "reply_truncated", "occurred_at", "text", "truncated"] {
            exchange.set_item(key, source.get_item(key)?)?;
        }
        if i == 0 {
            data.set_item("private_day_context", &exchange)?;
        } else {
            earlier.append(exchange)?;
        }
    }
    if !earlier.is_empty() {
        data.set_item("earlier", &earlier)?;
    }
    set_body(body, &data, review_followup(name, character, contact, revisit))
}

#[pyfunction]
fn review_prepare_family(
    body: &Obj<'_>, name: &str, character: &str, context: &Obj<'_>, revisit: bool,
) -> PyResult<()> {
    if !context.is_truthy()? || !yes(&get(context, "available")?)
        || !no(&get(context, "is_execution_permission")?) || !get(context, "family_moment")?.is_instance_of::<PyDict>()
    {
        return Err(PyValueError::new_err("A family review requires fresh, private context"));
    }
    let py = body.py();
    let moment = context.get_item("family_moment")?.cast::<PyDict>()?.copy()?;
    let local = if !revisit && moment.contains("review_until")? {
        let (local, until) = review_clock_context(context)?;
        moment.set_item("review_until", stamp(&until)?)?;
        local
    } else {
        local_time(context)?.2
    };
    let data = PyDict::new(py);
    data.set_item("local_now", local.call_method0("isoformat")?)?;
    data.set_item("family", &moment)?;
    let recent = PyList::empty(py);
    let sources = context.get_item("sources")?.get_item(PySlice::new(py, 0, 3, 1))?;
    for source in sources.try_iter()? {
        let source = source?;
        let row = PyDict::new(py);
        row.set_item("at", source.get_item("occurred_at")?)?;
        row.set_item("text", source.get_item("text")?)?;
        row.set_item("partial", source.get_item("truncated")?)?;
        row.set_item("eva", get(&source, "reply_text")?)?;
        row.set_item("eva_partial", get(&source, "reply_partial")?)?;
        recent.append(row)?;
    }
    data.set_item("recent", recent)?;
    set_body(body, &data, review_family(name, character, moment.as_any(), revisit)?)
}
