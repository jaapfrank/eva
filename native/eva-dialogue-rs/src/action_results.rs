//! Bind immutable RPC contracts once. A write receipt is never a state observation.
use super::{
    chain_checks::{digest, json},
    conversation_rules::{attrs, get, Dict},
    Obj,
};
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyDict, PyList, PyTuple},
};
pub(crate) mod verification;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(action_read_method, m)?)?;
    m.add_function(wrap_pyfunction!(action_validate_exchange, m)?)?;
    m.add_function(wrap_pyfunction!(action_provider_evidence, m)?)?;
    m.add_function(wrap_pyfunction!(action_project_result, m)?)?;
    verification::register(m)
}
const API: &str = "eva.application.action_chain_exchange";
const EXEC: &str = "eva.contracts.execution";
const CONN: &str = "eva.contracts.connector";
const RPC: &str = "eva.contracts.connector_rpc";
const TIME: &str = "eva.contracts.timestamps";
fn bad<T>(message: impl Into<String>) -> PyResult<T> {
    Err(PyValueError::new_err(message.into()))
}
fn instance(value: &Obj<'_>, module: &str, name: &str) -> PyResult<bool> {
    value.is_instance(&value.py().import(module)?.getattr(name)?)
}
fn parse<'p>(value: &Obj<'p>, attr: &str) -> PyResult<Obj<'p>> {
    value
        .py()
        .import(TIME)?
        .call_method1("parse_utc_timestamp", (value.getattr(attr)?,))
}
fn stamp<'p>(t: &Obj<'p>) -> PyResult<Obj<'p>> {
    t.py()
        .import(TIME)?
        .call_method1("format_utc_timestamp", (t,))
}
fn inside(t: &Obj<'_>, start: &Obj<'_>, end: &Obj<'_>, error: &str) -> PyResult<()> {
    if start.le(t)? && t.le(end)? {
        Ok(())
    } else {
        bad(error)
    }
}
fn same(left: &Obj<'_>, right: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    for k in keys {
        if !left.getattr(*k)?.eq(right.getattr(*k)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn derived<'p>(id: &Obj<'p>, label: &str) -> PyResult<Obj<'p>> {
    let uuid = id.py().import("uuid")?;
    uuid.call_method1("uuid5", (uuid.call_method1("UUID", (id,))?, label))
}
#[pyfunction]
fn action_read_method(operation: &str) -> &'static str {
    if operation == "effect.readback" {
        "effect.readback"
    } else {
        "resource.read"
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn action_validate_exchange<'p>(
    tenant: &Obj<'p>,
    attempt: &Obj<'p>,
    initialize: &Obj<'p>,
    invoke: &Obj<'p>,
    manifest: &Obj<'p>,
    result: &Obj<'p>,
    observed: &Obj<'p>,
    recorded: &Obj<'p>,
    retention: &Obj<'p>,
    intent: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = tenant.py();
    let api = py.import(API)?;
    let effect = !intent.is_none();
    let kind = if effect { "effect" } else { "read" };
    if !instance(
        attempt,
        EXEC,
        if effect {
            "EffectAttempt"
        } else {
            "ReadAttempt"
        },
    )? {
        return bad("provider exchange has an inconsistent intent");
    }
    let time = py.import(TIME)?;
    for (value, label) in [
        (observed, "observed_at"),
        (recorded, "recorded_at"),
        (retention, "retention_until"),
    ] {
        time.call_method1("require_utc_second", (value, label))?;
    }
    if effect && !intent.getattr("state")?.eq("dispatch_authorized")? {
        return bad("effect result requires a dispatch-authorized intent");
    }
    if !attempt.getattr("state")?.eq("dispatch_authorized")?
        || !attempt.getattr("response_sha256")?.is_none()
    {
        return bad(if effect {
            "effect result requires a dispatch-authorized attempt"
        } else {
            "provider result requires a dispatch-authorized read attempt"
        });
    }
    if observed.lt(parse(attempt, "created_at")?)? {
        return bad(format!(
            "provider observation precedes {kind} authorization"
        ));
    }
    if recorded.lt(observed)? {
        return bad("provider result recording precedes observation");
    }
    if retention.lt(recorded)? {
        return bad("provider result retention ends before recording");
    }

    let env = invoke.getattr("params")?;
    let init = initialize.getattr("params")?;
    let grant = init.getattr("capability_grant")?;
    let operation = env.getattr("operation")?;
    let method = if effect {
        "effect.execute"
    } else {
        action_read_method(operation.extract()?)
    };
    if !invoke.getattr("method")?.eq(method)?
        || !env.getattr("tenant_id")?.eq(tenant.str()?)?
        || (effect
            && (!same(attempt, intent, &["effect_intent_id"])?
                || !env
                    .getattr("request_id")?
                    .eq(intent.getattr("idempotency_key")?)?
                || !same(
                    &env,
                    intent,
                    &[
                        "operation",
                        "resource_scope",
                        "connector_binding_id",
                        "capability_id",
                    ],
                )?
                || !env
                    .getattr("request_payload_sha256")?
                    .eq(intent.getattr("frozen_payload_sha256")?)?))
        || !digest(&env)?.eq(attempt.getattr("request_sha256")?)?
        || !same(
            &env,
            attempt,
            &[
                "connector_manifest_sha256",
                "capability_grant_id",
                "credential_grant_id",
                "deadline",
            ],
        )?
        || !same(
            &env,
            &init,
            &[
                "correlation_id",
                "connector_id",
                "connector_manifest_sha256",
                "deadline",
            ],
        )?
        || !env
            .getattr("connector_binding_id")?
            .eq(init.getattr("connector_binding")?.getattr("binding_id")?)?
        || !same(
            &env,
            &grant,
            &["capability_id", "operation", "resource_scope"],
        )?
        || !env
            .getattr("request_payload_sha256")?
            .eq(grant.getattr("authorized_payload_sha256")?)?
        || !grant
            .getattr("grant_id")?
            .eq(attempt.getattr("capability_grant_id")?)?
        || !same(
            &init.getattr("credential_grant")?,
            attempt,
            &["credential_grant_id"],
        )?
    {
        return bad(format!("provider exchange binds another {kind} attempt"));
    }
    if !digest(manifest)?.eq(attempt.getattr("connector_manifest_sha256")?)? {
        return bad(format!(
            "selected connector manifest differs from {kind} attempt"
        ));
    }
    invoke.call_method1("validate_against_initialize", (initialize, manifest))?;
    let mut schema = None;
    for item in manifest.getattr("operations")?.try_iter()? {
        let item = item?;
        if item.getattr("operation")?.eq(&operation)? {
            if item.getattr("writes_provider_state")?.is_truthy()? == effect {
                schema = Some(item.getattr("output_schema_sha256")?);
            }
            break;
        }
    }
    let Some(schema) = schema else {
        return bad(if effect {
            "effect result requires a state-writing manifest operation"
        } else {
            "read operation is absent from connector manifest or writes provider state"
        });
    };
    let success = instance(result, RPC, "ConnectorInvokeSuccess")?;
    if success {
        result.call_method1("validate_against_request", (invoke, manifest))?;
    } else {
        // model_copy(update=...) bypasses both phase validators. Recheck the
        // small failure record before classifying a potentially delivered call.
        let contract = if instance(result, RPC, "ConnectorErrorResponse")? {
            "ConnectorErrorResponse"
        } else if instance(result, RPC, "ConnectorProtocolFailure")? {
            "ConnectorProtocolFailure"
        } else {
            return bad("unsupported connector response");
        };
        py.import(RPC)?
            .getattr(contract)?
            .call_method1("model_validate", (json(result)?,))?;
    }
    let hash = api.call_method1("canonical_sha256", (result,))?;
    if success {
        let response = result.getattr("result")?;
        let completed = parse(&response, "completed_at")?;
        if !effect && completed.gt(parse(&env, "deadline")?)? {
            return bad("provider completion exceeds the read deadline");
        }
        inside(
            &completed,
            observed,
            recorded,
            "provider completion is outside the host observation window",
        )?;
        if !same(&response, attempt, &["request_sha256"])? {
            return bad(if effect {
                "provider result binds another effect request"
            } else {
                "provider success binds another read request"
            });
        }
        let outcome = response.getattr("outcome")?;
        return api.call_method1(
            "ValidatedExchange",
            (hash, completed, outcome.getattr("kind")?, outcome, schema),
        );
    }
    let failure = if instance(result, RPC, "ConnectorErrorResponse")? {
        let request = if result
            .getattr("request_contract")?
            .extract::<&str>()?
            .ends_with("InitializeRequest/v1")
        {
            initialize
        } else {
            invoke
        };
        let error = result.getattr("error")?;
        let kw = PyDict::new(py);
        kw.set_item(
            "external_io_may_have_started",
            error.getattr("external_io_possible")?,
        )?;
        result.call_method("validate_against_request", (request,), Some(&kw))?;
        error.getattr("failure_class")?
    } else {
        let request = if result.getattr("phase")?.eq("initialize")? {
            initialize
        } else {
            invoke
        };
        if !result.getattr("request_id")?.eq(request.getattr("id")?)?
            || !result.getattr("request_sha256")?.eq(digest(request)?)?
            || !parse(result, "observed_at")?.eq(observed)?
        {
            return bad(if effect {
                "provider protocol failure binds another effect exchange"
            } else {
                "provider protocol failure binds another exchange"
            });
        }
        result.getattr("failure_class")?
    };
    api.call_method1(
        "ValidatedExchange",
        (hash, observed, failure, py.None(), schema),
    )
}

#[pyfunction]
fn action_provider_evidence<'p>(
    tenant: &Obj<'p>,
    attempt: &Obj<'p>,
    result: &Obj<'p>,
    recorded: &Obj<'p>,
    retention: &Obj<'p>,
    hash: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    // The standalone API has no validated exchange. Never stamp an old
    // fingerprint onto a different result with the same request ID.
    if !digest(result)?.eq(hash)? {
        return bad("provider evidence digest differs from result");
    }
    bound_evidence(tenant, attempt, result, recorded, retention, hash)
}
fn bound_evidence<'p>(
    tenant: &Obj<'p>,
    attempt: &Obj<'p>,
    result: &Obj<'p>,
    recorded: &Obj<'p>,
    retention: &Obj<'p>,
    hash: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = tenant.py();
    let kind = if instance(attempt, EXEC, "EffectAttempt")? {
        "effect"
    } else {
        "read"
    };
    let id = attempt.getattr(format!("{kind}_attempt_id"))?;
    let evidence = derived(&id, "provider-evidence:v1")?;
    let data = PyDict::new(py);
    data.set_item("schema_version", 2)?;
    data.set_item("contract", "EvidenceEnvelope/v2")?;
    data.set_item("evidence_id", evidence.str()?)?;
    data.set_item("tenant_id", tenant.str()?)?;
    data.set_item("aggregate_type", format!("action_chain_{kind}_attempt"))?;
    data.set_item("aggregate_id", id)?;
    data.set_item("sequence", 1)?;
    data.set_item("idempotency_key", "provider-result:v1")?;
    data.set_item("producer", format!("eva.action_chain.{kind}.executor"))?;
    data.set_item("subject_contract", result.getattr("contract")?)?;
    data.set_item(
        "subject_id",
        result.getattr(if instance(result, RPC, "ConnectorProtocolFailure")? {
            "request_id"
        } else {
            "id"
        })?,
    )?;
    data.set_item("subject_payload_sha256", hash)?;
    for key in ["object_ref_id", "object_sha256", "predecessor_sha256"] {
        data.set_item(key, py.None())?;
    }
    data.set_item("provenance_refs", PyList::empty(py))?;
    data.set_item("captured_at", stamp(recorded)?)?;
    data.set_item("privacy_class", "confidential")?;
    data.set_item("retention_until", stamp(retention)?)?;
    Ok((
        evidence,
        py.import("eva.contracts.evidence")?
            .getattr("EvidenceEnvelopeV2")?
            .call_method1("model_validate", (data,))?,
    ))
}

fn model<'p>(name: &str, data: &Obj<'p>) -> PyResult<Obj<'p>> {
    data.py()
        .import(EXEC)?
        .getattr(name)?
        .call_method1("model_validate", (data,))
}
struct ResultView<'p> {
    attempt: Obj<'p>,
    observed: Obj<'p>,
    completed: Obj<'p>,
    hash: Obj<'p>,
    outcome: Obj<'p>,
    schema: Obj<'p>,
    evidence_id: Obj<'p>,
}
impl<'p> ResultView<'p> {
    fn record(
        &self,
        contract: &str,
        id: &str,
        attempt_id: &str,
        label: &str,
    ) -> PyResult<Dict<'p>> {
        let d = PyDict::new(self.attempt.py());
        d.set_item("schema_version", 1)?;
        d.set_item("contract", contract)?;
        d.set_item(
            id,
            derived(&self.attempt.getattr(attempt_id)?, label)?.str()?,
        )?;
        d.set_item("evidence_ref", self.evidence_id.str()?)?;
        Ok(d)
    }
    fn receipt(&self, intent: &Obj<'p>, accepted: bool) -> PyResult<Obj<'p>> {
        let o = &self.outcome;
        let d = self.record(
            "EffectReceipt/v1",
            "receipt_id",
            "effect_attempt_id",
            "receipt:v1",
        )?;
        attrs(
            &d,
            &self.attempt,
            &["effect_intent_id", "effect_attempt_id"],
        )?;
        d.set_item("decision", if accepted { "accepted" } else { "rejected" })?;
        d.set_item(
            "request_payload_sha256",
            intent.getattr("frozen_payload_sha256")?,
        )?;
        if accepted {
            inside(
                &parse(o, "provider_time")?,
                &self.observed,
                &self.completed,
                "provider receipt time is outside the effect window",
            )?;
            attrs(
                &d,
                o,
                &[
                    "provider_resource_id",
                    "provider_receipt_sha256",
                    "provider_time",
                ],
            )?;
        } else {
            d.set_item("provider_resource_id", o.py().None())?;
            d.set_item("provider_receipt_sha256", o.getattr("evidence_sha256")?)?;
            d.set_item("provider_time", stamp(&self.completed)?)?;
        }
        model("EffectReceipt", &d)
    }
    fn normalized(&self, readback: bool) -> PyResult<Obj<'p>> {
        let payload = self.outcome.getattr("payload")?;
        if readback && payload.is_none() {
            return Ok(payload);
        }
        if !payload.getattr("output_schema_sha256")?.eq(&self.schema)? {
            return bad(if readback {
                "provider readback uses another output schema"
            } else {
                "provider result uses another output schema"
            });
        }
        if instance(&payload, CONN, "InlinePayload")? {
            return payload.getattr("normalized_payload");
        }
        let handle = payload
            .py()
            .import("builtins")?
            .call_method1("getattr", (&payload, "object_handle", payload.py().None()))?;
        if handle.is_none() {
            return bad("provider read payload is not typed");
        }
        json(&handle)
    }
    fn observation(&self, invoke: &Obj<'p>, readback: bool) -> PyResult<Obj<'p>> {
        let o = &self.outcome;
        let d = self.record(
            "ReadObservation/v1",
            "observation_id",
            "read_attempt_id",
            "observation:v1",
        )?;
        attrs(&d, &self.attempt, &["read_intent_id", "read_attempt_id"])?;
        attrs(&d, o, &["provider_resource_id"])?;
        let retrieved = if readback {
            let payload = invoke.getattr("params")?.getattr("request_payload")?;
            if !invoke.getattr("method")?.eq("effect.readback")?
                || !payload.is_instance_of::<PyDict>()
                || !o
                    .getattr("idempotency_key")?
                    .eq(get(&payload, "idempotencyKey")?)?
                || !o
                    .getattr("request_sha256")?
                    .eq(get(&payload, "requestSha256")?)?
                || !o
                    .getattr("provider_resource_id")?
                    .eq(get(&payload, "providerResourceId")?)?
            {
                return bad("provider readback binds another effect request");
            }
            let at = parse(o, "observed_at")?;
            inside(
                &at,
                &self.observed,
                &self.completed,
                "provider readback is outside the host/completion window",
            )?;
            let value = PyDict::new(o.py());
            value.set_item("idempotencyKey", o.getattr("idempotency_key")?)?;
            value.set_item("matchStatus", o.getattr("match_status")?)?;
            value.set_item("payload", self.normalized(true)?)?;
            value.set_item("requestSha256", o.getattr("request_sha256")?)?;
            d.set_item("normalized_value", value)?;
            d.set_item("response_sha256", digest(o)?)?;
            at
        } else {
            d.set_item("normalized_value", self.normalized(false)?)?;
            attrs(&d, o, &["response_sha256"])?;
            let at = parse(o, "retrieved_at")?;
            inside(
                &at,
                &self.observed,
                &self.completed,
                "provider retrieval is outside the host/completion window",
            )?;
            at
        };
        d.set_item("observed_at", stamp(&self.observed)?)?;
        d.set_item("retrieved_at", stamp(&retrieved)?)?;
        d.set_item("trust", "untrusted_external")?;
        model("ReadObservation", &d)
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn action_project_result<'p>(
    tenant: &Obj<'p>,
    attempt: &Obj<'p>,
    initialize: &Obj<'p>,
    invoke: &Obj<'p>,
    manifest: &Obj<'p>,
    result: &Obj<'p>,
    observed: &Obj<'p>,
    recorded: &Obj<'p>,
    retention: &Obj<'p>,
    intent: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let exchange = action_validate_exchange(
        tenant, attempt, initialize, invoke, manifest, result, observed, recorded, retention,
        intent,
    )?;
    let hash = exchange.getattr("result_sha256")?;
    let (evidence_id, evidence) =
        bound_evidence(tenant, attempt, result, recorded, retention, &hash)?;
    let v = ResultView {
        attempt: attempt.clone(),
        observed: observed.clone(),
        completed: exchange.getattr("completed_at")?,
        outcome: exchange.getattr("outcome")?,
        hash,
        schema: exchange.getattr("output_schema_sha256")?,
        evidence_id,
    };
    let py = attempt.py();
    let kind = exchange.getattr("kind")?;
    let data = json(attempt)?;
    let none = py.None().into_bound(py);
    if intent.is_none() {
        let (state, record) = if instance(&v.outcome, CONN, "ReadOk")? {
            ("observed", v.observation(invoke, false)?)
        } else if instance(&v.outcome, CONN, "ReadbackResult")? {
            ("observed", v.observation(invoke, true)?)
        } else {
            let state = match kind.extract::<&str>()? {
                "rate_limited" => "rate_limited",
                "ambiguous_transport" => "ambiguous",
                "definitive_reject"
                | "transient_read_failure"
                | "policy_denied"
                | "internal_failure" => "rejected",
                _ => return bad("provider result is not a business-read outcome"),
            };
            (state, none.clone())
        };
        data.set_item("state", state)?;
        data.set_item(
            "response_sha256",
            if state == "ambiguous" { &none } else { &v.hash },
        )?;
        return py
            .import("eva.application.action_chain_read_results")?
            .call_method1(
                "ProjectedActionChainReadResult",
                (
                    model("ReadAttempt", &data)?,
                    evidence,
                    record,
                    result,
                    v.hash,
                ),
            );
    }
    let (state, next, receipt) = if instance(&v.outcome, CONN, "EffectResponse")? {
        (
            "provider_accepted",
            "provider_accepted",
            v.receipt(intent, true)?,
        )
    } else if instance(&v.outcome, CONN, "DefinitiveReject")? {
        (
            "definitive_reject",
            "provider_rejected",
            v.receipt(intent, false)?,
        )
    } else {
        match kind.extract::<&str>()? {
            "rate_limited" => ("rate_limited", "waiting_breaker", none.clone()),
            "ambiguous_transport" => ("ambiguous_transport", "ambiguous", none.clone()),
            "policy_denied" => ("policy_denied", "blocked", none.clone()),
            "internal_failure" => ("internal_failure", "blocked", none.clone()),
            _ => return bad("provider result is not a business-effect outcome"),
        }
    };
    data.set_item("state", state)?;
    data.set_item(
        "error_class",
        if state == "provider_accepted" {
            "none"
        } else {
            state
        },
    )?;
    if next == "blocked" {
        data.set_item("dispatch_permit_sha256", &none)?;
    }
    data.set_item(
        "response_sha256",
        if next == "blocked" || next == "ambiguous" {
            &none
        } else {
            &v.hash
        },
    )?;
    let updated = json(intent)?;
    updated.set_item("state", next)?;
    py.import("eva.application.action_chain_effect_results")?
        .call_method1(
            "ProjectedActionChainEffectResult",
            (
                model("EffectIntent", &updated)?,
                model("EffectAttempt", &data)?,
                evidence,
                receipt,
                result,
                v.hash,
            ),
        )
}
