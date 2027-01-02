//! Terminal provider records share one classifier. A receipt acknowledges a dispatch,
//! while only a separately bound readback can provide evidence of physical state.
use crate::chain_checks::{digest, json, same};
use crate::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

type Fields<'p> = Bound<'p, PyDict>;
type Projection<'p> = (Fields<'p>, Option<&'static str>, Option<Fields<'p>>);

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(chain_result, m)?)?;
    m.add_function(wrap_pyfunction!(chain_readback, m)?)
}

fn normalized<'p>(payload: &Obj<'p>) -> PyResult<Obj<'p>> {
    if payload.is_none() {
        return Ok(payload.clone());
    }
    let models = payload.py().import("eva.contracts.connector")?;
    if payload.is_instance(&models.getattr("InlinePayload")?)? {
        return payload.getattr("normalized_payload");
    }
    if !payload.is_instance(&models.getattr("ObjectPayload")?)? {
        return Err(PyValueError::new_err("provider read payload is not typed"));
    }
    json(&payload.getattr("object_handle")?)
}

fn readback_value<'p>(outcome: &Obj<'p>) -> PyResult<Fields<'p>> {
    let value = PyDict::new(outcome.py());
    value.set_item("idempotencyKey", outcome.getattr("idempotency_key")?)?;
    value.set_item("matchStatus", outcome.getattr("match_status")?)?;
    value.set_item("payload", normalized(&outcome.getattr("payload")?)?)?;
    value.set_item("requestSha256", outcome.getattr("request_sha256")?)?;
    Ok(value)
}

fn within_window(
    exchange: &Obj<'_>,
    observed_at: &Obj<'_>,
    time: &Obj<'_>,
    error: &'static str,
) -> PyResult<()> {
    let instant = time
        .py()
        .import("eva.contracts.timestamps")?
        .call_method1("parse_utc_timestamp", (time,))?;
    if instant.lt(observed_at)? || instant.gt(exchange.getattr("completed_at")?)? {
        return Err(PyValueError::new_err(error));
    }
    Ok(())
}

fn observation<'p>(
    exchange: &Obj<'p>,
    invoke: &Obj<'p>,
    observed_at: &Obj<'p>,
    outcome: &Obj<'p>,
    readback: bool,
) -> PyResult<Fields<'p>> {
    let payload = outcome.getattr("payload")?;
    if !readback && payload.is_none() {
        return Err(PyValueError::new_err("provider read payload is not typed"));
    }
    if readback {
        let request = invoke.getattr("params")?.getattr("request_payload")?;
        if invoke.getattr("method")?.ne("effect.readback")?
            || !request.is_instance_of::<PyDict>()
            || outcome
                .getattr("idempotency_key")?
                .ne(request.call_method1("get", ("idempotencyKey",))?)?
            || outcome
                .getattr("request_sha256")?
                .ne(request.call_method1("get", ("requestSha256",))?)?
            || outcome
                .getattr("provider_resource_id")?
                .ne(request.call_method1("get", ("providerResourceId",))?)?
        {
            return Err(PyValueError::new_err(
                "provider readback binds another effect request",
            ));
        }
    }
    let time = outcome.getattr(if readback {
        "observed_at"
    } else {
        "retrieved_at"
    })?;
    within_window(
        exchange,
        observed_at,
        &time,
        if readback {
            "provider readback is outside the host/completion window"
        } else {
            "provider retrieval is outside the host/completion window"
        },
    )?;
    if !payload.is_none() && !same(&payload, exchange, &["output_schema_sha256"])? {
        return Err(PyValueError::new_err(if readback {
            "provider readback uses another output schema"
        } else {
            "provider result uses another output schema"
        }));
    }
    let fields = PyDict::new(outcome.py());
    fields.set_item(
        "provider_resource_id",
        outcome.getattr("provider_resource_id")?,
    )?;
    fields.set_item("retrieved_at", time)?;
    if readback {
        fields.set_item("normalized_value", readback_value(outcome)?)?;
        fields.set_item("response_sha256", digest(outcome)?)?;
    } else {
        fields.set_item("normalized_value", normalized(&payload)?)?;
        fields.set_item("response_sha256", outcome.getattr("response_sha256")?)?;
    }
    Ok(fields)
}

fn receipt<'p>(
    exchange: &Obj<'p>,
    observed_at: &Obj<'p>,
    outcome: &Obj<'p>,
    accepted: bool,
) -> PyResult<Fields<'p>> {
    let py = outcome.py();
    let fields = PyDict::new(py);
    if accepted {
        let time = outcome.getattr("provider_time")?;
        within_window(
            exchange,
            observed_at,
            &time,
            "provider receipt time is outside the effect window",
        )?;
        fields.set_item("decision", "accepted")?;
        fields.set_item(
            "provider_resource_id",
            outcome.getattr("provider_resource_id")?,
        )?;
        fields.set_item(
            "provider_receipt_sha256",
            outcome.getattr("provider_receipt_sha256")?,
        )?;
        fields.set_item("provider_time", time)?;
    } else {
        fields.set_item("decision", "rejected")?;
        fields.set_item("provider_resource_id", py.None())?;
        fields.set_item(
            "provider_receipt_sha256",
            outcome.getattr("evidence_sha256")?,
        )?;
        fields.set_item(
            "provider_time",
            py.import("eva.contracts.timestamps")?
                .call_method1("format_utc_timestamp", (exchange.getattr("completed_at")?,))?,
        )?;
    }
    Ok(fields)
}

#[pyfunction]
fn chain_result<'p>(
    exchange: &Obj<'p>,
    attempt: &Obj<'p>,
    invoke: &Obj<'p>,
    observed_at: &Obj<'p>,
) -> PyResult<Projection<'p>> {
    let py = exchange.py();
    let models = py.import("eva.contracts.connector")?;
    let effect = attempt.is_instance(
        &py.import("eva.contracts.execution")?
            .getattr("EffectAttempt")?,
    )?;
    let outcome = exchange.getattr("outcome")?;
    let kind = exchange.getattr("kind")?;
    let typed = |name: &str| outcome.is_instance(&models.getattr(name)?);
    // Only supervisor failures may lack an outcome. A forged kind must not
    // manufacture a response hash, dispatch permit, receipt or observation.
    let kind = kind.extract::<&str>()?;
    let (state, intent, record) = match (effect, kind) {
        (false, "read_ok") if typed("ReadOk")? => (
            "observed",
            None,
            Some(observation(exchange, invoke, observed_at, &outcome, false)?),
        ),
        (false, "readback") if typed("ReadbackResult")? => (
            "observed",
            None,
            Some(observation(exchange, invoke, observed_at, &outcome, true)?),
        ),
        (true, "effect_response") if typed("EffectResponse")? => (
            "provider_accepted",
            Some("provider_accepted"),
            Some(receipt(exchange, observed_at, &outcome, true)?),
        ),
        (true, "definitive_reject") if typed("DefinitiveReject")? => (
            "definitive_reject",
            Some("provider_rejected"),
            Some(receipt(exchange, observed_at, &outcome, false)?),
        ),
        (_, "rate_limited") if typed("RateLimited")? => {
            ("rate_limited", effect.then_some("waiting_breaker"), None)
        }
        (_, "ambiguous_transport") if outcome.is_none() || typed("AmbiguousTransport")? => (
            if effect {
                "ambiguous_transport"
            } else {
                "ambiguous"
            },
            effect.then_some("ambiguous"),
            None,
        ),
        (_, "policy_denied") if typed("PolicyDenied")? => (
            if effect { "policy_denied" } else { "rejected" },
            effect.then_some("blocked"),
            None,
        ),
        (_, "internal_failure") if outcome.is_none() || typed("InternalFailure")? => (
            if effect {
                "internal_failure"
            } else {
                "rejected"
            },
            effect.then_some("blocked"),
            None,
        ),
        (false, "definitive_reject") if typed("DefinitiveReject")? => ("rejected", None, None),
        (false, "transient_read_failure") if typed("TransientReadFailure")? => {
            ("rejected", None, None)
        }
        _ => {
            return Err(PyValueError::new_err(if effect {
                "provider result is not a business-effect outcome"
            } else {
                "provider result is not a business-read outcome"
            }))
        }
    };
    let updates = PyDict::new(py);
    updates.set_item("state", state)?;
    let blocked = intent == Some("blocked");
    if blocked || matches!(state, "ambiguous" | "ambiguous_transport") {
        updates.set_item("response_sha256", py.None())?;
    } else {
        updates.set_item("response_sha256", exchange.getattr("result_sha256")?)?;
    }
    if effect {
        updates.set_item(
            "error_class",
            if state == "provider_accepted" {
                "none"
            } else {
                state
            },
        )?;
        if blocked {
            updates.set_item("dispatch_permit_sha256", py.None())?;
        }
    }
    Ok((updates, intent, record))
}

#[pyfunction]
fn chain_readback<'p>(
    effect: &Obj<'p>,
    receipt: &Obj<'p>,
    read_intent: &Obj<'p>,
    read_attempt: &Obj<'p>,
    observation: &Obj<'p>,
    evidence: &Obj<'p>,
    provider_result: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let rpc = provider_result.py().import("eva.contracts.connector_rpc")?;
    if !provider_result.is_instance(&rpc.getattr("ConnectorInvokeSuccess")?)? {
        return Err(PyValueError::new_err(
            "stored provider result is not an effect readback",
        ));
    }
    let result = provider_result.getattr("result")?;
    let outcome = result.getattr("outcome")?;
    let models = outcome.py().import("eva.contracts.connector")?;
    if !outcome.is_instance(&models.getattr("ReadbackResult")?)? {
        return Err(PyValueError::new_err(
            "stored provider result is not an effect readback",
        ));
    }
    let resource = receipt.getattr("provider_resource_id")?;
    let frozen = effect.getattr("frozen_payload_sha256")?;
    if effect.getattr("state")?.ne("provider_accepted")?
        || receipt.getattr("decision")?.ne("accepted")?
        || resource.is_none()
        || !same(receipt, effect, &["effect_intent_id"])?
        || receipt.getattr("request_payload_sha256")?.ne(&frozen)?
        || read_intent.getattr("purpose")?.ne("effect_verify")?
        || read_intent.getattr("operation")?.ne("effect.readback")?
        || !same(read_intent, effect, &["effect_intent_id"])?
        || read_attempt.getattr("state")?.ne("observed")?
        || !same(read_attempt, read_intent, &["read_intent_id"])?
        || result.getattr("operation")?.ne("effect.readback")?
        || result
            .getattr("request_id")?
            .ne(provider_result.getattr("id")?)?
        || !same(
            &result,
            read_attempt,
            &["request_sha256", "connector_manifest_sha256"],
        )?
        || outcome.getattr("provider_resource_id")?.ne(&resource)?
        || !same(&outcome, observation, &["provider_resource_id"])?
        || !same(&outcome, effect, &["idempotency_key"])?
        || outcome.getattr("request_sha256")?.ne(&frozen)?
        || !same(
            observation,
            read_attempt,
            &["read_intent_id", "read_attempt_id"],
        )?
        || observation
            .getattr("retrieved_at")?
            .ne(outcome.getattr("observed_at")?)?
        || observation
            .getattr("evidence_ref")?
            .ne(evidence.getattr("evidence_id")?)?
        || evidence
            .getattr("aggregate_type")?
            .ne("action_chain_read_attempt")?
        || evidence
            .getattr("aggregate_id")?
            .ne(read_attempt.getattr("read_attempt_id")?)?
        || evidence
            .getattr("subject_contract")?
            .ne(provider_result.getattr("contract")?)?
        || evidence
            .getattr("subject_id")?
            .ne(provider_result.getattr("id")?)?
        || evidence
            .getattr("subject_payload_sha256")?
            .ne(read_attempt.getattr("response_sha256")?)?
        || read_attempt
            .getattr("response_sha256")?
            .ne(digest(provider_result)?)?
        || observation
            .getattr("response_sha256")?
            .ne(digest(&outcome)?)?
    {
        return Err(PyValueError::new_err(
            "stored effect readback proof binds another action",
        ));
    }
    let value = readback_value(&outcome)?;
    if observation.getattr("normalized_value")?.ne(&value)? {
        return Err(PyValueError::new_err(
            "stored effect readback observation differs",
        ));
    }
    value
        .get_item("payload")?
        .ok_or_else(|| PyValueError::new_err("missing readback payload"))
}
