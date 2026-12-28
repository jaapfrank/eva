//! Idle maintenance. Keep foreground precedence across every blocking call.
//! Budget reservation, durable claim and provider completion are separate.
use crate::memory::{now, report, stopped, Obj};
use pyo3::exceptions::{PyException, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyTuple};

enum Next {
    Continue,
    Pause,
}

fn scoped_now<'py>(w: &Obj<'py>, scope: &Bound<'py, PyTuple>) -> PyResult<Bound<'py, PyDict>> {
    let kw = now(w)?;
    for (name, value) in ["tenant_id", "installation_id", "principal_id"]
        .into_iter()
        .zip(scope.iter())
    {
        kw.set_item(name, value)?;
    }
    Ok(kw)
}

fn reflect_one<'py>(
    w: &Obj<'py>,
    scope: &Bound<'py, PyTuple>,
    claimed: &mut bool,
) -> PyResult<Next> {
    let budget = w.getattr("_reflection_budget")?;
    let admission = if !budget.is_none() {
        let admission = budget.call_method(
            "admit_background_reflection",
            (),
            Some(&scoped_now(w, scope)?),
        )?;
        let admitted = admission
            .getattr_opt("admitted")?
            .filter(|value| value.is_instance_of::<PyBool>())
            .ok_or_else(|| {
                PyRuntimeError::new_err("background reflection budget returned an invalid decision")
            })?;
        if !admitted.is_truthy()? {
            return Ok(Next::Continue);
        }
        Some(admission)
    } else {
        None
    };
    // The reservation itself may have filled the last slot.
    let check = PyDict::new(w.py());
    check.set_item("check_capacity", false)?;
    if !w
        .call_method("_idle_ready", (), Some(&check))?
        .is_truthy()?
    {
        return Ok(Next::Pause);
    }
    if let Some(claim) = w
        .getattr("_outbox")?
        .getattr_opt("claim_reflection_scope")?
        .filter(|f| f.is_callable())
    {
        if !claim.call(scope, Some(&now(w)?))?.is_truthy()? {
            return Ok(Next::Continue);
        }
        *claimed = true;
    }
    if !w.call_method0("_idle_due")?.is_truthy()? {
        return Ok(Next::Continue);
    }
    let receipt = w
        .getattr("_memory")?
        .call_method1("maintain_person_scope", scope)?;
    // A recorder failure cannot make a settled provider call eligible again.
    *claimed = true;
    if let (Some(recorder), Some(admission)) = (
        budget
            .getattr_opt("record_reflection_completed")?
            .filter(|f| f.is_callable()),
        admission,
    ) {
        let args = scoped_now(w, scope)?;
        args.set_item("admission", admission)?;
        args.set_item("receipt", receipt)?;
        if let Err(error) = recorder.call((), Some(&args)) {
            if !error.is_instance_of::<PyException>(w.py()) {
                return Err(error);
            }
            let kw = PyDict::new(w.py());
            kw.set_item("private", true)?;
            w.call_method(
                "_remember_error",
                (
                    error.value(w.py()),
                    "reflection completion recording failed: ",
                ),
                Some(&kw),
            )?;
        }
    }
    Ok(Next::Continue)
}

#[pyfunction]
pub(super) fn memory_reflect(w: &Obj<'_>) -> PyResult<()> {
    if stopped(w)? || !w.call_method0("_activity_due")?.is_truthy()? {
        return Ok(());
    }
    // Required expiry runs before the optional model capacity check.
    let storage = w.getattr("_storage_budget")?;
    if !storage.is_none() {
        match storage.call_method("claim_expired", (), Some(&now(w)?)) {
            Err(error) => report(w, error, "")?,
            Ok(expired) => {
                for job in expired.try_iter()? {
                    if stopped(w)? {
                        return Ok(());
                    }
                    if let Err(e) = w.call_method("_remove_job", (job?,), Some(&now(w)?)) {
                        report(w, e, "")?;
                    }
                }
            }
        }
    }
    if !w.call_method0("_idle_ready")?.is_truthy()? {
        return Ok(());
    }
    if let Some(compact) = w
        .getattr("_outbox")?
        .getattr_opt("compact_day_sources")?
        .filter(|f| f.is_callable())
    {
        if let Err(e) = w.call_method1("_compact_day", (compact,)) {
            report(w, e, "day text lifecycle: ")?;
        }
    }
    let scopes = w.call_method0("_take_scopes")?.cast_into::<PyTuple>()?;
    for (index, scope) in scopes.iter().enumerate() {
        let defer = || w.call_method1("_defer_scopes", (scopes.get_slice(index, scopes.len()),));
        if !w.call_method0("_idle_ready")?.is_truthy()? {
            defer()?;
            return Ok(());
        }
        if !w.call_method0("_reflection_has_capacity")?.is_truthy()? {
            defer()?;
            break; // Other idle tasks have independent budgets.
        }
        if !w.call_method0("_idle_due")?.is_truthy()? {
            defer()?;
            return Ok(());
        }
        let mut claimed = false;
        match reflect_one(w, scope.cast::<PyTuple>()?, &mut claimed) {
            Ok(Next::Continue) => (),
            Ok(Next::Pause) => {
                defer()?;
                return Ok(());
            }
            Err(error) => {
                report(w, error, "")?;
                if !claimed {
                    w.call_method1("_defer_scopes", ((scope,),))?;
                }
            }
        }
    }
    for task in w.getattr("_idle_tasks")?.try_iter()? {
        if !w.call_method0("_idle_ready")?.is_truthy()? {
            return Ok(());
        }
        if let Err(e) = task?.call0() {
            report(w, e, "")?;
        }
    }
    w.call_method0("_touch")?;
    Ok(())
}
