//! One release scan for both reads and effects. The adapter supplies a proof
//! reader on its open transaction. Every dependency must have succeeded by the
//! instant recorded in the root event, irrespective of its execution type.
use super::ledger::{check, reject, valid_payload};
use super::*;
use pyo3::types::PySet;

pub(super) fn identity<'p>(uuid: &Obj<'p>, raw: &Obj<'p>, error: &Obj<'p>, msg: &str) -> PyResult<Obj<'p>> {
    match uuid.call1((raw.str()?,)) {
        Err(e) if e.is_instance_of::<PyTypeError>(raw.py()) || e.is_instance_of::<PyValueError>(raw.py()) => {
            let err = PyErr::from_value(error.call1((msg,))?);
            err.set_cause(raw.py(), Some(e));
            Err(err)
        }
        other => other,
    }
}
fn context<'p>(
    event: &Obj<'p>,
    kind: &str,
    id: &Obj<'p>,
    plan: &Obj<'p>,
    thread: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = event.py();
    let payload = event.getattr("payload")?;
    let msg = format!("{kind} advance event envelope differs");
    check(
        event.getattr("operation_id")?.eq(thread)?
            && payload.len()? == 2
            && has(&payload, &["checkpoint", "data"])?
            && valid_payload(event)?,
        error,
        &msg,
    )?;
    let cp = get(&payload, "checkpoint")?;
    let d = get(&payload, "data")?;
    check(
        cp.is_instance_of::<PyDict>() && d.is_instance_of::<PyDict>(),
        error,
        if kind == "effect" { &msg } else { "read advance event payload is invalid" },
    )?;
    let expected = PyDict::new(py);
    expected.set_item("checkpoint_id", event.getattr("checkpoint_id")?.str()?)?;
    expected.set_item("deadline", plan.getattr("deadline")?)?;
    expected.set_item("last_error_fingerprint", py.None())?;
    expected.set_item("operation_id", thread)?;
    expected.set_item("phase", "action_chain_continuation")?;
    expected.set_item("retry_count", 0)?;
    expected.set_item("revision", integer(event, "sequence")?)?;
    expected.set_item("status", "active")?;
    expected.set_item(
        "updated_at",
        py.import("eva.contracts.timestamps")?
            .call_method1("format_utc_timestamp", (event.getattr("occurred_at")?,))?,
    )?;
    let ctx = get(&d, "transition_context")?;
    let attention = match py
        .import("eva.contracts.lifecycle")?
        .getattr("AttentionWake")?
        .call_method1("model_validate", (get(&d, "attention")?,))
    {
        Err(e) if e.is_instance_of::<PyValueError>(py) => {
            let err = PyErr::from_value(error.call1((format!("{kind} advance attention is invalid"),))?);
            err.set_cause(py, Some(e));
            return Err(err);
        }
        other => other?,
    };
    let state = attention.getattr("state")?;
    check(
        cp.eq(expected)?
            && ctx.is_instance_of::<PyDict>()
            && d.len()? == 5
            && has(
                &d,
                &[
                    "attention",
                    "attention_payload_sha256",
                    "attention_revision",
                    "plan_id",
                    "transition_context",
                ],
            )?
            && (state.eq("pending")? || state.eq("waiting")?)
            && get(&d, "attention_payload_sha256")?.eq(digest(&attention)?)?
            && get(&d, "attention_revision")?.eq(event.getattr("sequence")?)?
            && get(&d, "plan_id")?.eq(id.str()?)?,
        error,
        &format!("{kind} advance attention binding differs"),
    )?;
    ctx.cast::<PyDict>()?.copy()
}
#[allow(clippy::too_many_arguments)]
fn release<'p>(
    kind: &str,
    source: &Obj<'p>,
    by_id: &Dict<'p>,
    ctx: &Obj<'p>,
    at: &Obj<'p>,
    uuid: &Obj<'p>,
    released: &Bound<'p, PySet>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let raw = get(ctx, "released_step_ids")?;
    check(raw.is_instance_of::<PyList>(), error, &format!("{kind} advance released-step set is invalid"))?;
    let mut previous = String::new();
    let mut ids = Vec::new();
    for item in raw.try_iter()? {
        let item = item?;
        let id = identity(uuid, &item, error, &format!("{kind} advance released-step identity is invalid"))?;
        let canonical = id.str()?.extract::<String>()?;
        check(
            item.eq(&canonical)? && canonical > previous,
            error,
            &format!("{kind} advance released-step order differs"),
        )?;
        previous = canonical;
        ids.push(id);
    }
    let msg = format!("{kind} advance released an ineligible dependency");
    for id in ids {
        let Some(row) = by_id.get_item(&id)? else {
            return reject(error, &msg);
        };
        let deps = row.getattr("dependency_step_ids")?;
        check(deps.contains(source)?, error, &msg)?;
        for dependency in deps.try_iter()? {
            let Some(parent) = by_id.get_item(dependency?)? else {
                return reject(error, &msg);
            };
            check(
                parent.getattr("state")?.eq("succeeded")? && parent.getattr("updated_at")?.le(at)?,
                error,
                &msg,
            )?;
        }
        if kind == "read" {
            check(
                row.getattr("state")?.ne("pending")? && integer(&row, "revision")?.ge(2)?,
                error,
                "read advance dependency was not released",
            )?;
        }
        released.add(id)?;
    }
    Ok(())
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_advances<'p>(
    kind: &str,
    plan_id: &Obj<'p>,
    plan: &Obj<'p>,
    thread: &Obj<'p>,
    rows: &Obj<'p>,
    events: &Obj<'p>,
    proof: &Obj<'p>,
    latest: &Obj<'p>,
    root: &Obj<'p>,
    effects: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<(Option<Obj<'p>>, Bound<'p, PySet>)> {
    let py = plan.py();
    let uuid = py.import("uuid")?.getattr("UUID")?;
    let by_id = PyDict::new(py);
    let completed = PyDict::new(py);
    let progressed = PySet::empty(py)?;
    for item in rows.try_iter()? {
        let row = item?;
        let key = row.getattr("plan_step_id")?;
        by_id.set_item(&key, &row)?;
        if row.getattr("effect_class")?.eq(kind)? && row.getattr("state")?.eq("succeeded")? {
            completed.set_item(&key, &row)?;
        }
        if kind == "read"
            && row.getattr("dependency_step_ids")?.is_truthy()?
            && integer(&row, "revision")?.ge(2)?
        {
            progressed.add(key)?;
        }
    }
    check(events.len()? == completed.len(), error, &format!("succeeded {kind} advance cardinality differs"))?;
    let contexts = PyDict::new(py);
    let released = PySet::empty(py)?;
    for event in events.try_iter()? {
        let event = event?;
        let ctx = context(&event, kind, plan_id, plan, thread, error)?;
        let key = identity(
            &uuid,
            &get(&ctx, &format!("{kind}_step_id"))?,
            error,
            &format!("{kind} advance step identity is invalid"),
        )?;
        let Some(row) = completed.get_item(&key)? else {
            return reject(error, &format!("{kind} advance refers to another or duplicate step"));
        };
        completed.del_item(&key)?;
        let at = event.getattr("occurred_at")?;
        proof.call1((&row, &ctx, &at))?;
        release(kind, &key, &by_id, &ctx, &at, &uuid, &released, error)?;
        contexts.set_item(integer(&event, "sequence")?, ctx)?;
    }
    if kind == "read" {
        if !effects.is_none() {
            released.call_method1("update", (effects,))?;
        }
        check(progressed.eq(&released)?, error, "dependent step progress lacks one read advance")?;
    }
    let head = latest.call0()?;
    let event = head.getattr("event_type")?;
    let current = get(root, "transition_context")?;
    if event.eq(format!("ACTION_CHAIN_{}_DEPENDENCIES_RELEASED", kind.to_uppercase()))? {
        let expected =
            contexts.get_item(integer(&head, "sequence")?)?.unwrap_or_else(|| py.None().into_bound(py));
        check(
            current.is_instance_of::<PyDict>() && current.eq(&expected)?,
            error,
            &format!("current {kind} advance context differs"),
        )?;
        return Ok((Some(expected), released));
    }
    if kind == "read"
        && !current.is_none()
        && event.ne("ACTION_CHAIN_EFFECT_DEPENDENCIES_RELEASED")?
        && event.ne("ACTION_CHAIN_EFFECT_CANCELLED")?
    {
        return reject(error, "non-advance root event contains read advance context");
    }
    Ok((None, released))
}
