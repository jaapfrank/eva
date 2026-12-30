//! Exact pre-dispatch evidence for the narrow host recovery routes.
use super::*;
const EXEC: &str = "eva.application.initiative_execution";
const SCOPE: &str = "no_task_tool_dispatch_not_zero_model_or_database_usage";
const CONTRACT: &str = "NativePreparationRecoveryEvidence/v1";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, mandate_context, mandate_unstarted, mandate_preparation, mandate_certificate)
}
#[pyfunction]
fn mandate_context<'p>(turn: &Obj<'p>, guard: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let native =
        turn.getattr("conversation_id")?.call_method1("startswith", ("initiative-task:",))?.is_truthy()?;
    if native == guard.is_none() {
        let reason = if native {
            "native initiative requires its durable host execution context"
        } else {
            "initiative context cannot authorize a user turn"
        };
        return Err(custom(&py.import(EXEC)?.getattr("ConversationConflict")?, reason));
    }
    if native {
        guard.call_method1("check", (turn,))?;
    }
    Ok(guard.clone())
}

fn exact_spec(spec: &Obj<'_>) -> PyResult<bool> {
    let class = spec
        .py()
        .import("eva.contracts.delegated_digital_work")?
        .getattr("DelegatedInitiativeDigitalWorkSpec")?;
    Ok(spec.get_type().is(&class))
}
fn stopped_or_leased(work: &Obj<'_>) -> PyResult<bool> {
    for name in ["lease_owner", "lease_expires_at", "stop_requested_at", "result"] {
        if !work.getattr(name)?.is_none() {
            return Ok(true);
        }
    }
    Ok(false)
}
#[pyfunction]
fn mandate_unstarted(work: &Obj<'_>) -> PyResult<bool> {
    Ok(exact_spec(&work.getattr("spec")?)?
        && work.getattr("state")?.eq("needs_help")?
        && work.getattr("error_code")?.eq("unstarted_profile_superseded")?
        && work.getattr("claim_count")?.eq(0)?
        && work.getattr("call_id")?.is_none()
        && work.getattr("call_started_at")?.is_none()
        && !stopped_or_leased(work)?
        && work.getattr("usage")?.is_none())
}
fn cause<'p>(producer: &Obj<'p>, error: &Obj<'p>) -> PyResult<Obj<'p>> {
    producer
        .py()
        .import(EXEC)?
        .getattr("_PREPARATION_FAILURE_PRODUCERS")?
        .call_method1("get", ((producer, error),))
}
fn certified(value: &Obj<'_>) -> PyResult<bool> {
    value.py().import(EXEC)?.getattr("_CERTIFIED_PREPARATION_EVIDENCE_SHA256")?.contains(checksum(value)?)
}
#[pyfunction]
fn mandate_preparation<'p>(work: &Obj<'p>) -> PyResult<Option<Dict<'p>>> {
    let py = work.py();
    let spec = work.getattr("spec")?;
    if !exact_spec(&spec)? {
        return Ok(None);
    }
    let producer = spec.getattr("worker_program_sha256")?;
    let error = work.getattr("error_fingerprint")?;
    let why = cause(&producer, &error)?;
    let usage = work.getattr("usage")?;
    if why.is_none()
        || !work.getattr("state")?.eq("ambiguous")?
        || !work.getattr("error_code")?.eq("internal_error")?
        || !work.getattr("claim_count")?.eq(1)?
        || !work.getattr("call_id")?.is_truthy()?
        || work.getattr("call_started_at")?.is_none()
        || work.getattr("completed_at")?.is_none()
        || stopped_or_leased(work)?
        || usage.is_none()
        || !usage.getattr("measurement")?.eq("partial")?
        || !usage.getattr("completed_model_responses")?.eq(1)?
        || !usage.getattr("tool_calls")?.eq(0)?
    {
        return Ok(None);
    }
    let proof = fields!(py,"contract"=>CONTRACT,"cause"=>why,"work_id"=>spec.getattr("work_id")?,"spec_sha256"=>spec.getattr("sha256")?,
        "call_id"=>work.getattr("call_id")?,"producer_program_sha256"=>producer,"error_fingerprint"=>error,
        "usage_sha256"=>checksum(&usage.call_method0("to_payload")?)?,"scope"=>SCOPE);
    Ok(certified(&proof)?.then_some(proof))
}
#[pyfunction]
pub(super) fn mandate_certificate(value: &Obj<'_>, work_id: &Obj<'_>, spec: &Obj<'_>) -> PyResult<bool> {
    let Ok(d) = value.cast::<PyDict>() else {
        return Ok(false);
    };
    if !exact(
        d,
        &[
            "contract",
            "cause",
            "work_id",
            "spec_sha256",
            "call_id",
            "producer_program_sha256",
            "error_fingerprint",
            "usage_sha256",
            "scope",
        ],
    )? {
        return Ok(false);
    }
    let id = get(value, "call_id")?;
    let why = get(value, "cause")?;
    Ok(get(value, "contract")?.eq(CONTRACT)?
        && get(value, "work_id")?.eq(work_id)?
        && get(value, "spec_sha256")?.eq(spec)?
        && id.is_instance_of::<PyString>()
        && id.is_truthy()?
        && digest(&get(value, "usage_sha256")?.str()?.extract::<String>()?)
        && !why.is_none()
        && why.eq(cause(&get(value, "producer_program_sha256")?, &get(value, "error_fingerprint")?)?)?
        && get(value, "scope")?.eq(SCOPE)?
        && certified(value)?)
}
