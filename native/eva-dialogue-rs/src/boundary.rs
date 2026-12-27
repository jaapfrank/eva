//! Channel authority and foreground control. The scope check precedes every
//! consent lookup. The existing resolver is the only source of active grants.
use super::{Obj, CONTEXT, INITIATIVE};
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;

#[pyfunction]
pub(super) fn admit_turn_audience(
    py: Python<'_>,
    runtime: &Obj<'_>,
    turn: &Obj<'_>,
) -> PyResult<()> {
    runtime.call_method1(
        "_require_runtime_scope",
        (turn.getattr("tenant_id")?, turn.getattr("installation_id")?),
    )?;
    let audience = turn.getattr("audience")?;
    let kind: String = audience.getattr("kind")?.extract()?;
    let (source, id_field, ref_field, missing, failed, revoked) = match kind.as_str() {
        "private_person" => return Ok(()),
        "household" => (
            "_household_consent",
            "household_id",
            "household_consent_ref",
            "household turn has no mandate verifier",
            "household turn mandate could not be verified",
            "household turn mandate is not active and exact",
        ),
        "telegram_group" => (
            "_group_consent",
            "group_chat_id",
            "consent_ref",
            "Telegram group turn has no consent verifier",
            "Telegram group turn consent could not be verified",
            "Telegram group turn consent is not active and exact",
        ),
        _ => return Err(PyValueError::new_err("invalid turn audience")),
    };
    let resolver = runtime
        .getattr_opt(source)?
        .filter(|v| !v.is_none())
        .ok_or_else(|| PyValueError::new_err(missing))?;
    let id = audience.getattr(id_field)?;
    let expected = audience.getattr(ref_field)?;
    if id.is_none() || expected.is_none() {
        return Err(PyValueError::new_err(revoked));
    }

    let active = (|| -> PyResult<Obj<'_>> {
        let clock = py.import("eva.bootstrap.runtime")?;
        let timezone = PyDict::new(py);
        timezone.set_item("tz", clock.getattr("UTC")?)?;
        let precision = PyDict::new(py);
        precision.set_item("microsecond", 0)?;
        let now = clock
            .getattr("datetime")?
            .call_method("now", (), Some(&timezone))?
            .call_method("replace", (), Some(&precision))?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("principal_id", turn.getattr("principal_id")?)?;
        kwargs.set_item(id_field, id)?;
        kwargs.set_item("now", now)?;
        resolver.call_method("active_reference", (), Some(&kwargs))
    })()
    .map_err(|error| {
        if !error.is_instance_of::<PyException>(py) {
            return error;
        }
        let failure = PyValueError::new_err(failed);
        failure.set_cause(py, Some(error));
        failure
    })?;
    if active.ne(&expected)? {
        return Err(PyValueError::new_err(revoked));
    }
    Ok(())
}

#[pyfunction]
pub(super) fn admit_voice_turn<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    py.import(super::CANCEL)?
        .call_method0("check_cancellation")?;
    runtime.call_method1("admit_turn_audience", (turn,))?;
    runtime
        .call_method1("_journal", (turn,))?
        .call_method1("admit_voice_ingress", (turn,))
}

#[pyfunction]
pub(super) fn respond<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    recent_messages: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    if !py
        .import(INITIATIVE)?
        .call_method0("current_initiative")?
        .is_none()
    {
        // Background work owns its error and repair boundary.
        return runtime.call_method1("_respond_admitted", (turn, recent_messages));
    }
    match runtime.getattr_opt("_cold_path")?.filter(|v| !v.is_none()) {
        Some(cold) => py.import(CONTEXT)?.call_method1(
            "inside",
            (
                cold.call_method0("foreground")?,
                wrap_pyfunction!(foreground, py)?,
                runtime,
                turn,
                recent_messages,
            ),
        ),
        None => foreground(py, runtime, turn, recent_messages),
    }
}

#[pyfunction]
fn foreground<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    recent_messages: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let err = match runtime.call_method1("_respond_admitted", (turn, recent_messages)) {
        Ok(reply) => return Ok(reply),
        Err(error) if error.is_instance_of::<PyException>(py) => error,
        Err(error) => return Err(error),
    };
    let error = err.value(py);
    let contracts = py.import("eva.adapters.model.contracts")?;
    if error.is_instance(&contracts.getattr("ConversationModelRateLimited")?)?
        || error.is_instance(&contracts.getattr("ConversationModelUnavailable")?)?
        || error.is_instance(
            &py.import("eva.adapters.projection.hindsight")?
                .getattr("HindsightProjectionUnavailable")?,
        )?
    {
        return Err(err);
    }
    let repair = py
        .import("eva.bootstrap.self_repair")?
        .call_method1("repair_failed_turn", (runtime, turn, error))?;
    if repair.is_none() {
        return Err(err);
    }
    Ok(repair)
}
