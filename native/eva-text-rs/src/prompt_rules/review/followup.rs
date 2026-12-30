//! Project minimal private and family exchanges. Both routes use the same
//! local-time window for a requested follow-up, including the quiet boundary.
use super::*;
use pyo3::exceptions::{PyKeyError, PyTypeError};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(review_clock, m)?)?;
    m.add_function(wrap_pyfunction!(review_allowed, m)?)?;
    m.add_function(wrap_pyfunction!(review_prepare, m)?)
}

fn local_time<'p>(context: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = context.py();
    let zone = py
        .import("eva.application.cron_schedule")?
        .call_method0("configured_timezone")?;
    let now = py
        .import("eva.contracts.timestamps")?
        .call_method1("parse_utc_timestamp", (context.get_item("as_of")?,))?;
    Ok((now.call_method1("astimezone", (zone,))?, now))
}

#[pyfunction]
fn review_clock<'p>(context: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = context.py();
    let (local, now) = local_time(context)?;
    let policy = py.import("eva.application.calm_escalation")?.call_method1(
        "default_attention_policy",
        (local.getattr("tzinfo")?.getattr("key")?,),
    )?;
    let quiet = policy.getattr("quiet_start")?;
    let end = local
        .call_method1(
            "replace",
            (
                local.getattr("year")?,
                local.getattr("month")?,
                local.getattr("day")?,
                quiet.getattr("hour")?,
                quiet.getattr("minute")?,
                0,
                0,
            ),
        )?
        .call_method1("astimezone", (now.getattr("tzinfo")?,))?;
    let parse = py
        .import("eva.contracts.timestamps")?
        .getattr("parse_utc_timestamp")?;
    let deadline = if context.contains("family_moment")? {
        parse.call1((context.get_item("family_moment")?.get_item("review_until")?,))?
    } else {
        let at = context
            .get_item("sources")?
            .get_item(0)?
            .get_item("occurred_at")?;
        parse
            .call1((at,))?
            .add(py.import("datetime")?.call_method1("timedelta", (0, 6 * 3600))?)?
    };
    Ok((local, if end.lt(&deadline)? { end } else { deadline }))
}

fn within_window(context: &Obj<'_>, choice: &Obj<'_>) -> PyResult<bool> {
    let (now, until) = review_clock(context)?;
    let at = context
        .py()
        .import("eva.application.resident_attention")?
        .getattr("NextAttention")?
        .call_method1("from_payload", (choice,))?
        .getattr("at")?;
    Ok(now.lt(&at)? && at.lt(until)?)
}

#[pyfunction]
fn review_allowed(args: &Obj<'_>, contact: bool, context: &Obj<'_>, revisit: bool) -> PyResult<bool> {
    if !get(args, "initiative")?.is_none() || !get(args, "feedback_application")?.is_none() {
        return Ok(false);
    }
    let silence = args.get_item("disposition")?.eq("silence")?;
    if !silence
        && !revisit
        && context.is_truthy()?
        && context.contains("family_moment")?
        && yes(&get(&context.get_item("family_moment")?, "asked_later")?)
    {
        return Ok(false);
    }
    let choice = get(args, "next_attention")?;
    if !choice.is_none() {
        if !contact
            || revisit
            || !silence
            || !context.is_truthy()?
            || !choice.is_instance_of::<PyDict>()
            || !get(&choice, "source_event_id")?.is_none()
        {
            return Ok(false);
        }
        let py = args.py();
        match within_window(context, &choice) {
            Ok(false) => return Ok(false),
            Err(e)
                if e.is_instance_of::<PyValueError>(py)
                    || e.is_instance_of::<PyTypeError>(py)
                    || e.is_instance_of::<PyKeyError>(py) =>
            {
                return Ok(false)
            }
            Err(e) => return Err(e),
            _ => (),
        }
    }
    let urgency = args.get_item("urgency")?;
    let expression = args.get_item("expression")?;
    if silence {
        return Ok(urgency.eq(0)? && expression.is_none());
    }
    Ok(contact && urgency.eq(1)? && expression.is_instance_of::<PyString>() && expression.len()? <= 360)
}

fn stamp(until: &Obj<'_>) -> PyResult<String> {
    until.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?.extract()
}

#[pyfunction]
fn review_prepare(
    body: &Obj<'_>,
    name: &str,
    character: &str,
    contact: bool,
    context: &Obj<'_>,
    revisit: bool,
    family: bool,
) -> PyResult<()> {
    let py = context.py();
    let active = context.is_truthy()? && yes(&get(context, "available")?);
    let content = PyDict::new(py);
    let instruction = if family {
        if !active
            || !no(&get(context, "is_execution_permission")?)
            || !get(context, "family_moment")?.is_instance_of::<PyDict>()
        {
            return Err(PyValueError::new_err(
                "A family review requires fresh, private context",
            ));
        }
        let moment = context.get_item("family_moment")?.cast_into::<PyDict>()?.copy()?;
        let local = if !revisit && moment.contains("review_until")? {
            let (now, until) = review_clock(context)?;
            moment.set_item("review_until", stamp(&until)?)?;
            now
        } else {
            local_time(context)?.0
        };
        content.set_item("local_now", local.call_method0("isoformat")?)?;
        content.set_item("family", &moment)?;
        let recent = PyList::empty(py);
        for source in context.get_item("sources")?.try_iter()?.take(3) {
            let source = source?;
            let row = PyDict::new(py);
            for (dst, src) in [("at", "occurred_at"), ("text", "text"), ("partial", "truncated")] {
                row.set_item(dst, source.get_item(src)?)?;
            }
            row.set_item("eva", get(&source, "reply_text")?)?;
            row.set_item("eva_partial", get(&source, "reply_partial")?)?;
            recent.append(row)?;
        }
        content.set_item("recent", recent)?;
        review_family(name, character, &moment, revisit)?
    } else {
        if !active || !context.contains("sources")? || context.get_item("sources")?.len()? != 1 {
            return Err(PyValueError::new_err(
                "A private follow-up requires exactly one current exchange",
            ));
        }
        let source = context.get_item("sources")?.get_item(0)?;
        if !get(&source, "reply_text")?.is_truthy()? {
            return Err(PyValueError::new_err(
                "A private follow-up needs a retained reply",
            ));
        }
        let (local, until) = review_clock(context)?;
        content.set_item("as_of", context.get_item("as_of")?)?;
        content.set_item("local_now", local.call_method0("isoformat")?)?;
        content.set_item("review_until", stamp(&until)?)?;
        let row = PyDict::new(py);
        for key in [
            "reply_text",
            "reply_truncated",
            "occurred_at",
            "text",
            "truncated",
        ] {
            row.set_item(key, source.get_item(key)?)?;
        }
        content.set_item("private_day_context", row)?;
        review_followup(name, character, contact, revisit)
    };
    let message = PyDict::new(py);
    message.set_item("role", "user")?;
    message.set_item("type", "message")?;
    message.set_item("content", encoded(&content, false)?)?;
    body.set_item("input", PyList::new(py, [message])?)?;
    body.set_item("instructions", instruction)
}
