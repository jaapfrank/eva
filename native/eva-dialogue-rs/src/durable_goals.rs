//! Single-pass projection of admitted goal events. The database adapter
//! still owns transactional writes and the application owns typed contracts.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple};

#[pyfunction]
pub(super) fn goal_state<'p>(events: &Bound<'p, PyTuple>) -> PyResult<Obj<'p>> {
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
    let mut help = false;
    let mut reservations = 0;
    for event in events.iter().skip(1) {
        match event.getattr("event_type")?.cast::<PyString>()?.to_str()? {
            "GOAL_EVIDENCE_READ" => evidence = Some(event),
            "GOAL_PLAN_PIVOTED" => pivot = Some(event),
            "GOAL_EFFECT_COMPLETED" => effect = Some(event),
            "GOAL_FOLLOWUP_COMPLETED" => followup = Some(event),
            "GOAL_COMPLETED" | "GOAL_DELIVERY_FAILED" => delivery = Some(event),
            "GOAL_CANCELLED" => cancel = Some(event),
            "GOAL_NEEDS_HELP" => help = true,
            "GOAL_EFFECT_DISPATCH_RESERVED" => reservations += 1,
            _ => (),
        }
    }
    let reason = |d: &Obj<'p>| -> PyResult<Obj<'p>> {
        let v = d.call_method1("get", ("reason",))?;
        Ok(if v.is_instance_of::<PyString>() {
            v
        } else {
            none()
        })
    };
    let (mut sent, mut sent_reason, mut cancellation) = (none(), none(), none());
    let status = if let Some(row) = cancel {
        cancellation = reason(&data(&row)?)?;
        "cancelled"
    } else if help {
        "needs_help"
    } else if let Some(row) = delivery {
        let d = data(&row)?;
        sent = d.call_method1("get", ("status",))?;
        if !sent.eq("accepted")? && !sent.eq("rejected")? {
            return error("durable goal delivery result is malformed");
        }
        sent_reason = reason(&d)?;
        if row.getattr("event_type")?.eq("GOAL_COMPLETED")? {
            "completed"
        } else {
            "delivery_failed"
        }
    } else {
        "waiting"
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
    let read = |row: Option<Obj<'p>>, ty: &str, key: &str| -> PyResult<Obj<'p>> {
        let Some(row) = row else { return Ok(none()) };
        let raw = data(&row)?.call_method1("get", (key,))?;
        app.getattr(ty)?.call_method1("from_payload", (raw,))
    };
    let evidence = read(evidence, "GoalEvidence", "evidence")?;
    let first = read(effect, "GoalArtifact", "artifact")?;
    let result = if spec.getattr("followup_instruction")?.is_none() {
        first.clone()
    } else {
        read(followup, "GoalArtifact", "artifact")?
    };
    app.getattr("DurableGoalState")?.call1((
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
    ))
}
