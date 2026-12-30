//! Build the same connector initialization and invocation for replay of both
//! kinds of step. Effect execution is never inferred from a read operation.
use super::ledger::{check, reject};
use super::*;

fn rpc<'p>(name: &str, method: &str, id: &Obj<'p>, params: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = id.py();
    let d = PyDict::new(py);
    d.set_item("schema_version", 1)?;
    d.set_item("contract", format!("{name}/v1"))?;
    d.set_item("jsonrpc", "2.0")?;
    d.set_item("id", id)?;
    d.set_item("method", method)?;
    d.set_item("params", params)?;
    py.import("eva.contracts.connector_rpc")?.getattr(name)?.call_method1("model_validate", (d,))
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_exchange<'p>(
    attempt_id: &Obj<'p>,
    intent: &Obj<'p>,
    attempt: &Obj<'p>,
    manifest: &Obj<'p>,
    binding: &Obj<'p>,
    capability: &Obj<'p>,
    credential: &Obj<'p>,
    envelope: &Obj<'p>,
    connector: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = intent.py();
    let init_id = py.import("uuid")?.call_method1("uuid5", (attempt_id, "connector-initialize:v1"))?.str()?;
    let params = PyDict::new(py);
    params.set_item("protocol_version", "EvaConnectorProtocol/v1")?;
    params.set_item("request_id", &init_id)?;
    params.set_item("correlation_id", envelope.getattr("correlation_id")?)?;
    params.set_item("connector_id", binding.getattr("provider_id")?)?;
    params.set_item("connector_manifest_sha256", attempt.getattr("connector_manifest_sha256")?)?;
    params.set_item("worker_id", credential.getattr("worker_id")?)?;
    params.set_item("worker_executable_sha256", manifest.getattr("executable_sha256")?)?;
    params.set_item("connector_binding", json(binding)?)?;
    params.set_item("capability_manifest", json(manifest)?)?;
    params.set_item("capability_grant", json(capability)?)?;
    params.set_item("credential_grant", json(credential)?)?;
    params.set_item("deadline", intent.getattr("deadline")?)?;
    let initialize = rpc("ConnectorInitializeRequest", "connector.initialize", &init_id, &params)?;
    let method = if !connector.is_none() {
        "effect.execute"
    } else {
        match intent.getattr("operation")?.extract::<&str>()? {
            "effect.reconcile" => "effect.reconcile",
            "effect.readback" => "effect.readback",
            "connector.probe" => "connector.probe",
            _ => "resource.read",
        }
    };
    let request_id = if connector.is_none() {
        envelope.getattr("request_id")?
    } else {
        intent.getattr("idempotency_key")?
    };
    let invoke = rpc("ConnectorInvokeRequest", method, &request_id, &json(envelope)?)?;
    if !connector.is_none() {
        initialize.call_method1("validate_against_manifest", (connector,))?;
        invoke.call_method1("validate_against_initialize", (&initialize, connector))?;
    }
    Ok((initialize, invoke))
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_read_stage<'p>(
    attempt: &Obj<'p>,
    row: &Obj<'p>,
    provider: &Obj<'p>,
    authorized: &Obj<'p>,
    actual: &Obj<'p>,
    latest: &Obj<'p>,
    cp: &Obj<'p>,
    allow: bool,
    error: &Obj<'p>,
) -> PyResult<Option<Dict<'p>>> {
    let py = row.py();
    let expected = provider.cast::<PyDict>()?.copy()?;
    expected.set_item("provider_profile_revision", actual.get_item("provider_profile_revision")?)?;
    attrs(&expected, attempt, &["read_attempt_id", "read_intent_id", "request_sha256"])?;
    expected.set_item("read_attempt_payload_sha256", digest(authorized)?)?;
    let event = latest.getattr("event_type")?;
    let pending = attempt.getattr("state")?.eq("dispatch_authorized")?;
    let created = row.getattr("created_at")?;
    let updated = cp.getattr("updated_at")?;
    let stamp = get(actual, "provider_call_started_at")?;
    let timestamps = py.import("eva.contracts.timestamps")?;
    let phase = match event.extract::<&str>()? {
        "ACTION_CHAIN_READ_DISPATCH_AUTHORIZED" => {
            check(pending, error, "terminal read still has an authorization event")?;
            check(updated.eq(&created)?, error, "authorized read timeline binding differs")?;
            "action_chain_read_dispatch_authorized"
        }
        "ACTION_CHAIN_READ_PROVIDER_CALL_STARTED" => {
            check(pending, error, "terminal read still has a call-start event")?;
            check(
                stamp.eq(timestamps.call_method1("format_utc_timestamp", (&updated,))?)?
                    && updated.ge(created)?
                    && updated.lt(row.getattr("deadline")?)?,
                error,
                "authorized read provider-call time differs",
            )?;
            expected.set_item("provider_call_started_at", stamp)?;
            "action_chain_read_provider_call_started"
        }
        "ACTION_CHAIN_READ_OBSERVED"
        | "ACTION_CHAIN_READ_AMBIGUOUS"
        | "ACTION_CHAIN_READ_REJECTED"
        | "ACTION_CHAIN_READ_RATE_LIMITED" => {
            check(allow, error, "effect verification read cannot be terminal here")?;
            check(!pending, error, "authorized read has a terminal result event")?;
            let start = match timestamps.call_method1("parse_utc_timestamp", (stamp.str()?,)) {
                Err(e) if e.is_instance_of::<PyValueError>(py) => {
                    let err = PyErr::from_value(error.call1(("terminal read call-start time is invalid",))?);
                    err.set_cause(py, Some(e));
                    return Err(err);
                }
                other => other?,
            };
            check(
                start.ge(created)? && start.lt(row.getattr("deadline")?)? && start.le(updated)?,
                error,
                "terminal read call-start time differs",
            )?;
            expected.set_item("provider_call_started_at", stamp)?;
            return Ok(Some(expected));
        }
        _ => return reject(error, "authorized read timeline event differs"),
    };
    check(
        actual.eq(&expected)?
            && cp.getattr("phase")?.eq(phase)?
            && cp.getattr("status")?.eq("waiting_for_proof")?,
        error,
        "authorized read timeline binding differs",
    )?;
    Ok(None)
}
