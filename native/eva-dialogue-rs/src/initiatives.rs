//! Execute one durable initiative. The general executor owns authorization.
//! A delegated receipt is only a handoff, never a successful completion.
use super::Obj;
use pyo3::exceptions::{PyException, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::PyDict;

fn dispatch(
    worker: &Obj<'_>,
    store: &Obj<'_>,
    claim: &Obj<'_>,
    time: &Bound<'_, PyDict>,
) -> PyResult<&'static str> {
    let py = worker.py();
    let execute = worker.getattr("_execute_native")?;
    if execute.is_none() {
        return Err(PyRuntimeError::new_err(
            "native initiative executor unavailable",
        ));
    }
    let reply = execute.call1((claim,))?;
    let delegated = py
        .import(crate::INITIATIVE)?
        .getattr("NativeInitiativeDelegation")?;
    if reply.is_instance(&delegated)? {
        return Ok("pending");
    }
    let state = store.call_method("complete_native", (claim, reply), Some(time))?;
    Ok(
        if !state.is_none() && state.getattr("phase")?.eq("initiative_completed")? {
            "completed"
        } else {
            "blocked"
        },
    )
}

#[pyfunction]
pub(super) fn initiative_once(
    py: Python<'_>,
    worker: &Obj<'_>,
    tenant: &Obj<'_>,
    installation: &Obj<'_>,
    now: &Obj<'_>,
) -> PyResult<&'static str> {
    static ENTERED: std::sync::Once = std::sync::Once::new();
    ENTERED.call_once(|| {
        if std::env::var_os("JOURNAL_STREAM").is_some() {
            use std::io::Write;
            let _ = writeln!(std::io::stderr(), "Eva Rust active: personal initiatives");
        }
    });
    let store = worker.getattr("_store")?;
    let scope = kw!(py,"tenant_id"=>tenant,"installation_id"=>installation,"now"=>now);
    let completed = store.call_method("completed_unprojected", (), Some(&scope))?;
    let time = kw!(py,"now"=>now);
    if !completed.is_none() {
        crate::initiative_rules::reviews::initiative_project_exploration(worker, &completed, now)?;
        return Ok("projected");
    }
    let claim = store.call_method("claim_next", (), Some(&scope))?;
    if claim.is_none() {
        return Ok("idle");
    }
    if claim.getattr("execution_mode")?.eq("autonomous_task")? {
        return match dispatch(worker, &store, &claim, &time) {
            Err(e) if e.is_instance_of::<PyException>(py) => {
                store.call_method("block_native", (&claim, e.value(py)), Some(&time))?;
                Ok("blocked")
            }
            result => result,
        };
    }
    let exploration = match worker
        .getattr("_model")
        .and_then(|m| m.call_method1("explore", (&claim,)))
    {
        Ok(result) => result,
        Err(e) if e.is_instance_of::<PyException>(py) => {
            store.call_method("record_failure", (&claim, e.value(py)), Some(&time))?;
            return Ok("failed");
        }
        Err(e) => return Err(e),
    };
    // Persist first. If the projection fails, resume it before any new claim.
    let saved = store.call_method("complete", (claim, exploration), Some(&time))?;
    match crate::initiative_rules::reviews::initiative_project_exploration(worker, &saved, now) {
        Ok(_) => Ok("completed"),
        Err(e) if e.is_instance_of::<PyException>(py) => Ok("projection_failed"),
        Err(e) => Err(e),
    }
}

/// Optional work may use the host's alternate initiative grant. Neither
/// capacity path bypasses pending foreground work or the CPU quota.
#[pyfunction]
pub(super) fn idle_capacity(
    py: Python<'_>,
    model: &Obj<'_>,
    budget: &Obj<'_>,
    store: &Obj<'_>,
    initiative: &Obj<'_>,
    compute: &Obj<'_>,
) -> PyResult<bool> {
    if !model
        .call_method0("autonomous_admission_blocker")?
        .is_none()
    {
        return Ok(false);
    }
    let reflection = if budget.is_none() {
        false
    } else {
        let clock = py.import("eva.bootstrap.idle_capacity")?;
        let now = clock
            .getattr("datetime")?
            .call_method1("now", (clock.getattr("UTC")?,))?
            .call_method("replace", (), Some(&kw!(py,"microsecond"=>0)))?;
        budget
            .call_method("has_installation_capacity", (), Some(&kw!(py,"now"=>now)))?
            .is_truthy()?
    };
    if !reflection {
        if initiative.is_none() {
            return Ok(false);
        }
        match initiative.call0() {
            Ok(value) if value.is(true.into_pyobject(py)?.as_any()) => (),
            Ok(_) => return Ok(false),
            Err(e) if e.is_instance_of::<PyException>(py) => return Ok(false),
            Err(e) => return Err(e),
        }
    }
    if !store.is_none()
        && store
            .call_method0("has_pending_or_running_work")?
            .is_truthy()?
    {
        return Ok(false);
    }
    compute.call0()?.extract()
}
