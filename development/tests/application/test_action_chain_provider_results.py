"""Reproject real contract fixtures without calling a connector."""

import json
from functools import cache
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from eva.application import action_chain_exchange as exchange
from eva.application.action_chain_effect_results import ProjectedActionChainEffectResult, project_action_chain_effect_result
from eva.application.action_chain_effect_readback_results import project_action_chain_effect_readback
from eva.application.action_chain_read_results import project_action_chain_read_result
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256 as digest
from eva.contracts.connector import ConnectorManifest
from eva.contracts.connector_rpc import (
    ConnectorErrorResponse,
    ConnectorInitializeRequest,
    ConnectorInvokeRequest,
    ConnectorInvokeSuccess,
    classify_connector_protocol_failure,
)
from eva.contracts.execution import (
    EffectAttempt, EffectIntent, EffectReceipt, ReadAttempt, ReadIntent, ReadObservation,
)
from eva.contracts.timestamps import parse_utc_timestamp


@cache
def _corpus():
    path = Path(__file__).resolve().parents[3] / "deploy/schemas/contracts/contract-corpus-v1.json"
    corpus = json.loads(path.read_bytes())["cases"]
    return {item["caseId"]: item["wireUtf8"] for item in corpus if "wireUtf8" in item}


def _fixture(name):
    return json.loads(_corpus()["valid-" + name])


@pytest.mark.parametrize("kind", ["read", "effect"])
@pytest.mark.parametrize("case", ["success", "initialize", "invoke_external_io_possible", "rpc"])
def test_project_bound_result(kind, case, monkeypatch):
    effect = kind == "effect"
    manifest = _fixture("connector-manifest")
    init = _fixture("connector-initialize-request")
    invoke = _fixture("connector-invoke-request")
    params, envelope = init["params"], invoke["params"]
    tenant = UUID(int=1)
    for payload in (params["capability_grant"], params["connector_binding"], envelope):
        payload["tenant_id"] = str(tenant)
    if not effect:
        invoke["method"] = "resource.read"
        params["capability_manifest"].update(effect_class="read", maximum_freshness_ms=1000)
        manifest["operations"][0]["writes_provider_state"] = False
    manifest_hash = params["connector_manifest_sha256"] = envelope["connector_manifest_sha256"] = digest(manifest)
    attempt = _fixture(kind + "-attempt")
    attempt.update(state="dispatch_authorized", request_sha256=digest(envelope), response_sha256=None,
                   connector_manifest_sha256=manifest_hash, capability_grant_id=envelope["capability_grant_id"],
                   credential_grant_id=envelope["credential_grant_id"], **{kind + "_attempt_id": str(UUID(int=2))})
    now = parse_utc_timestamp(attempt["created_at"])
    kwargs: dict[str, Any] = dict(tenant_id=tenant, initialize=ConnectorInitializeRequest.model_validate(init),
                  invoke=ConnectorInvokeRequest.model_validate(invoke), manifest=ConnectorManifest.model_validate(manifest),
                  observed_at=now, recorded_at=now, retention_until=now)
    if effect:
        project = project_action_chain_effect_result
        intent = _fixture("effect-intent")
        intent.update(state="dispatch_authorized", idempotency_key=invoke["id"],
                      frozen_payload_sha256=envelope["request_payload_sha256"])
        attempt["dispatch_permit_sha256"] = "a" * 64
        kwargs.update(intent=EffectIntent.model_validate(intent), attempt=EffectAttempt.model_validate(attempt))
    else:
        project = project_action_chain_read_result
        kwargs.update(attempt=ReadAttempt.model_validate(attempt))

    if case == "success":
        success = _fixture("connector-invoke-success")
        success["result"].update(request_sha256=digest(envelope), connector_manifest_sha256=manifest_hash)
        if not effect:
            outcome = _fixture("connector-result-inline-null")["outcome"]
            outcome["payload"]["output_schema_sha256"] = manifest["operations"][0]["output_schema_sha256"]
            success["result"]["outcome"] = outcome
        result = ConnectorInvokeSuccess.model_validate(success)
        expected = "provider_accepted" if effect else "observed"
    elif case == "rpc":
        error = _fixture("connector-error-response")
        error.update(request_method=invoke["method"], request_sha256=digest(invoke))
        result = ConnectorErrorResponse.model_validate(error)
        expected = "internal_failure" if effect else "rejected"
    else:
        request = init if case == "initialize" else invoke
        result = classify_connector_protocol_failure(
            request_id=request["id"], request_sha256=digest(request), phase=case, violation="timeout",
            evidence_sha256="b" * 64, observed_at=attempt["created_at"],
        )
        expected = "internal_failure" if effect else "rejected"
        if case != "initialize":
            expected = "ambiguous_transport" if effect else "ambiguous"

    calls = []

    def counted(value):
        if value is result:
            calls.append(value)
        return digest(value)

    monkeypatch.setattr(exchange, "canonical_sha256", counted)
    monkeypatch.setitem(project.__globals__, "canonical_sha256", counted)
    projected = project(result=result, **kwargs)
    assert calls == [result]
    assert projected.provider_result is result
    assert projected.provider_result_sha256 == projected.evidence.subject_payload_sha256 == digest(result)
    assert projected.attempt.state == expected
    assert isinstance(projected, ProjectedActionChainEffectResult) == effect
    record = projected.receipt if isinstance(projected, ProjectedActionChainEffectResult) else projected.observation
    assert (record is not None) == (case == "success")
    has_response = case == "success" or (not effect and expected == "rejected")
    assert projected.attempt.response_sha256 == (digest(result) if has_response else None)
    if not effect:
        invalid = kwargs["attempt"].model_copy(update={"ordinal": 3})
        with pytest.raises(ValueError, match="ordinal"):
            project(result=result, **{**kwargs, "attempt": invalid})
    if case == "success":
        success["result"]["completed_at"] = envelope["deadline"]
        with pytest.raises(ValueError, match="outside the host observation window"):
            project(result=ConnectorInvokeSuccess.model_validate(success), **kwargs)
    else:
        with pytest.raises(ValueError, match="another .*exchange|other canonical request bytes"):
            project(result=result.model_copy(update={"request_sha256": "c" * 64}), **kwargs)


@pytest.mark.parametrize("kind, outcome, expected, intent, has_response", [
    ("read", {"kind": "definitive_reject", "provider_code": "no", "safe_message": "No",
              "evidence_sha256": "c" * 64}, "rejected", None, True),
    ("effect", {"kind": "definitive_reject", "provider_code": "no", "safe_message": "No",
                "evidence_sha256": "c" * 64}, "definitive_reject", "provider_rejected", True),
    ("effect", {"kind": "policy_denied", "policy_code": "denied", "safe_message": "No"},
     "policy_denied", "blocked", False),
    ("read", {"kind": "rate_limited", "retry_after_ms": 1000, "provider_code": "slow",
              "evidence_sha256": "d" * 64}, "rate_limited", None, True),
    ("effect", {"kind": "rate_limited", "retry_after_ms": 1000, "provider_code": "slow",
                "evidence_sha256": "d" * 64}, "rate_limited", "waiting_breaker", True),
])
def test_failure_projection_keeps_only_earned_response_and_receipt(kind, outcome, expected, intent, has_response):
    success = _fixture("connector-invoke-success")
    success["result"]["outcome"] = outcome
    result = ConnectorInvokeSuccess.model_validate(success)
    raw_attempt = dict(_fixture(kind + "-attempt"), state="dispatch_authorized", response_sha256=None)
    if kind == "effect":
        attempt = EffectAttempt.model_validate(dict(raw_attempt, dispatch_permit_sha256="b" * 64))
    else:
        attempt = ReadAttempt.model_validate(raw_attempt)
    at = parse_utc_timestamp(result.result.completed_at)
    bound = exchange.ValidatedExchange(digest(result), at, outcome["kind"], result.result.outcome, "a" * 64)

    updates, intent_state, receipt = engine().chain_result(bound, attempt, None, at)
    assert updates["state"] == expected
    assert updates["response_sha256"] == (digest(result) if has_response else None)
    assert intent_state == intent
    if intent == "blocked":
        assert updates["dispatch_permit_sha256"] is None
    if intent == "provider_rejected":
        assert receipt["decision"] == "rejected"
        assert receipt["provider_resource_id"] is None
        assert receipt["provider_receipt_sha256"] == outcome["evidence_sha256"]
    else:
        assert receipt is None


@pytest.mark.parametrize("accepted", [True, False])
def test_stored_readback_reuses_exact_observation_and_rejects_mismatched_proof(accepted):
    raw = _fixture("connector-result-readback")
    if not accepted:
        raw["outcome"].update(match_status="not_observed", payload=None)
    effect = EffectIntent.model_validate(dict(_fixture("effect-intent"), state="provider_accepted"))
    receipt = EffectReceipt.model_validate(_fixture("effect-receipt"))
    read_intent = ReadIntent.model_validate(dict(
        _fixture("read-intent"), purpose="effect_verify", operation="effect.readback",
        effect_intent_id=effect.effect_intent_id,
    ))
    request = {
        "idempotencyKey": effect.idempotency_key, "requestSha256": effect.frozen_payload_sha256,
        "providerResourceId": receipt.provider_resource_id,
    }
    call = _fixture("connector-invoke-request")
    call.update(id=raw["request_id"], method="effect.readback")
    call["params"].update(
        request_id=raw["request_id"], operation="effect.readback", correlation_id=raw["correlation_id"],
        request_payload=request, request_payload_sha256=digest(request),
        connector_manifest_sha256=raw["connector_manifest_sha256"],
    )
    invoke = ConnectorInvokeRequest.model_validate(call)
    raw["request_sha256"] = digest(invoke.params)
    provider = ConnectorInvokeSuccess.model_validate(
        dict(_fixture("connector-invoke-success"), id=raw["request_id"], result=raw)
    )
    outcome = provider.result.outcome
    attempt = ReadAttempt.model_validate(dict(
        _fixture("read-attempt"), read_attempt_id=str(UUID(int=3)), request_sha256=raw["request_sha256"],
        state="dispatch_authorized", response_sha256=None,
    ))
    at = parse_utc_timestamp(raw["completed_at"])
    bound = exchange.ValidatedExchange(digest(provider), at, "readback", outcome, "0" * 64)
    updates, _, record = engine().chain_result(bound, attempt, invoke, at)
    attempt = attempt.model_copy(update=updates)
    _, evidence = exchange.provider_evidence(UUID(int=1), attempt, provider, at, at, result_sha256=digest(provider))
    observation = ReadObservation.model_validate(dict(
        _fixture("read-observation"), **record, read_attempt_id=attempt.read_attempt_id,
        evidence_ref=evidence.evidence_id, trust="untrusted_external",
    ))
    kwargs: dict[str, Any] = dict(
        effect=effect, receipt=receipt, read_intent=read_intent, read_attempt=attempt,
        observation=observation, evidence=evidence, provider_result=provider,
    )
    proof = project_action_chain_effect_readback(**kwargs)
    assert proof.state == ({"starts_at": "2026-08-26T15:00:00Z"} if accepted else None)
    assert proof.readback.state_sha256 == digest(proof.state)
    assert proof.readback.match_status == raw["outcome"]["match_status"]

    wrong_evidence = evidence.model_copy(update={"subject_payload_sha256": "f" * 64})
    with pytest.raises(ValueError, match="proof binds another action"):
        project_action_chain_effect_readback(**dict(kwargs, evidence=wrong_evidence))
    wrong_observation = observation.model_copy(update={"normalized_value": {}})
    with pytest.raises(ValueError, match="observation differs"):
        project_action_chain_effect_readback(**dict(kwargs, observation=wrong_observation))
    call["params"]["request_payload"] = dict(request, providerResourceId="other")
    call["params"]["request_payload_sha256"] = digest(call["params"]["request_payload"])
    other = ConnectorInvokeRequest.model_validate(call)
    with pytest.raises(ValueError, match="readback binds another effect request"):
        engine().chain_result(bound, attempt, other, at)
