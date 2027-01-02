//! Single-pass projection of admitted goal events. The database adapter
//! still owns transactional writes and the application owns typed contracts.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple};

#[pyfunction]
pub(super) fn goal_state<'p>(events: &Bound<'p, PyTuple>) -> PyResult<Obj<'p>> {
    project(events, false)
}

/// Writers also need the exact prior rows for idempotent retries. Build their
/// index in the same pass, without allocating it for state-only reads.
#[pyfunction]
pub(super) fn goal_journal<'p>(events: &Bound<'p, PyTuple>) -> PyResult<Obj<'p>> {
    project(events, true)
}

fn project<'p>(events: &Bound<'p, PyTuple>, journal: bool) -> PyResult<Obj<'p>> {
    let py = events.py();
    let none = || py.None().into_bound(py);
    if events.is_empty() {
        return Ok(none());
    }
    let app = py.import("eva.application.durable_goals")?;
    let error = |msg: &str| -> PyResult<Obj<'p>> {
        Err(PyErr::from_value(
            app.getattr("DurableGoalError")?.call1((msg,))?,
        ))
    };
    let data = |event: &Obj<'p>| -> PyResult<Obj<'p>> {
        let d = event.getattr("payload")?.call_method1("get", ("data",))?;
        if !d.is_instance_of::<PyDict>() {
            return error("durable goal event data is malformed");
        }
        Ok(d)
    };
    let first = events.get_item(0)?;
    if !first.getattr("event_type")?.eq("GOAL_ADMITTED")? {
        return error("durable goal admission is missing");
    }
    let spec = app
        .getattr("DurableGoalSpec")?
        .call_method1("from_payload", (data(&first)?,))?;
    let (mut evidence, mut pivot, mut effect, mut followup, mut delivery, mut cancel) =
        (None, None, None, None, None, None);
    let latest = journal.then(|| PyDict::new(py));
    let two_steps = !spec.getattr("followup_instruction")?.is_none();
    let mut prepared = None;
    let mut help = None;
    let mut reservations = 0;
    for event in events.iter().skip(1) {
        let kind = event.getattr("event_type")?;
        if let Some(index) = &latest {
            index.set_item(&kind, &event)?;
        }
        match kind.cast::<PyString>()?.to_str()? {
            "GOAL_EVIDENCE_READ" => evidence = Some(event),
            "GOAL_PLAN_PIVOTED" => pivot = Some(event),
            "GOAL_EFFECT_COMPLETED" => effect = Some(event),
            "GOAL_FOLLOWUP_COMPLETED" => followup = Some(event),
            "GOAL_EFFECT_DISPATCH_RESERVED" => reservations += 1,
            "GOAL_DELIVERY_PREPARED" if effect.is_some() && (!two_steps || followup.is_some()) => {
                prepared = Some(event);
            }
            "GOAL_COMPLETED" | "GOAL_DELIVERY_FAILED" => {
                delivery = Some((event, prepared.take()));
            }
            "GOAL_CANCELLED" => cancel = Some(event),
            "GOAL_NEEDS_HELP" => help = Some(event),
            _ => (),
        }
    }
    let read = |row: Option<Obj<'p>>, ty: &str, key: &str| -> PyResult<Obj<'p>> {
        let Some(row) = row else { return Ok(none()) };
        let raw = data(&row)?.call_method1("get", (key,))?;
        app.getattr(ty)?.call_method1("from_payload", (raw,))
    };
    let evidence = read(evidence, "GoalEvidence", "evidence")?;
    let first = read(effect, "GoalArtifact", "artifact")?;
    let result = if !two_steps {
        first.clone()
    } else {
        read(followup, "GoalArtifact", "artifact")?
    };
    let reason = |d: &Obj<'p>| -> PyResult<Obj<'p>> {
        let v = d.call_method1("get", ("reason",))?;
        Ok(if v.is_instance_of::<PyString>() {
            v
        } else {
            none()
        })
    };
    let (mut sent, mut sent_reason, mut cancellation) = (none(), none(), none());
    let (status, terminal) = if let Some(row) = cancel {
        cancellation = reason(&data(&row)?)?;
        ("cancelled", Some(row))
    } else if let Some(row) = help {
        ("needs_help", Some(row))
    } else if let Some((row, prepared)) = delivery {
        let d = data(&row)?;
        sent = d.call_method1("get", ("status",))?;
        let completed = row.getattr("event_type")?.eq("GOAL_COMPLETED")?;
        if !sent.eq(if completed { "accepted" } else { "rejected" })? {
            return error("durable goal delivery result is malformed");
        }
        sent_reason = reason(&d)?;
        if completed {
            if first.is_none() || result.is_none() {
                return error("durable goal artifact is missing");
            }
            let Some(prepared) = prepared else {
                return error("durable goal delivery was not prepared");
            };
            let plan = data(&prepared)?;
            for (field, expected) in [
                ("artifact_sha256", result.getattr("content_sha256")?),
                ("goal_sha256", spec.getattr("sha256")?),
                ("recipient", spec.getattr("delivery_recipient")?),
            ] {
                if !d.call_method1("get", (field,))?.eq(&expected)?
                    || !plan.call_method1("get", (field,))?.eq(&expected)?
                {
                    return error("durable goal delivery binding differs");
                }
            }
            let key = app
                .getattr("DurableGoalWorker")?
                .call_method1("delivery_idempotency_key", (&spec, &result))?;
            if !plan.call_method1("get", ("idempotency_key",))?.eq(key)?
                || !d.call_method1("get", ("reason",))?.is_none()
            {
                return error("durable goal delivery binding differs");
            }
            ("completed", Some(row))
        } else {
            ("delivery_failed", Some(row))
        }
    } else {
        ("waiting", None)
    };
    let selected = if let Some(row) = pivot {
        let value = data(&row)?.call_method1("get", ("selected_instruction",))?;
        if !value.is_instance_of::<PyString>() || !value.eq(spec.getattr("pivot_instruction")?)? {
            return error("durable goal pivot is malformed");
        }
        value
    } else {
        spec.getattr("primary_instruction")?
    };
    let state = app.getattr("DurableGoalState")?.call1((
        spec,
        status,
        evidence,
        selected,
        result,
        sent,
        sent_reason,
        cancellation,
        first,
        reservations,
    ))?;
    match latest {
        Some(index) => Ok((state, index, terminal).into_pyobject(py)?.into_any()),
        None => Ok(state),
    }
}
