"""Reproject real contract fixtures without calling a connector."""

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

import pytest

from eva.application import action_chain_exchange as exchange
from eva.application.action_chain_effect_results import ProjectedActionChainEffectResult, project_action_chain_effect_result
from eva.application.action_chain_read_results import project_action_chain_read_result
from eva.contracts.canonical_json import canonical_sha256 as digest
from eva.contracts.connector import ConnectorManifest
from eva.contracts.connector_rpc import (
    ConnectorErrorResponse,
    ConnectorInitializeRequest,
    ConnectorInvokeRequest,
    ConnectorInvokeSuccess,
    classify_connector_protocol_failure,
)
from eva.contracts.execution import EffectAttempt, EffectIntent, ReadAttempt
from eva.contracts.timestamps import parse_utc_timestamp


@pytest.mark.parametrize("kind", ["read", "effect"])
@pytest.mark.parametrize("case", ["success", "initialize", "invoke_external_io_possible", "rpc"])
def test_project_bound_result(kind, case, monkeypatch):
    path = Path(__file__).resolve().parents[3] / "deploy/schemas/contracts/contract-corpus-v1.json"
    corpus = {item["caseId"]: item["wireUtf8"] for item in json.loads(path.read_bytes())["cases"] if "wireUtf8" in item}

    def fixture(name):
        return json.loads(corpus["valid-" + name])

    effect = kind == "effect"
    manifest = fixture("connector-manifest")
    init = fixture("connector-initialize-request")
    invoke = fixture("connector-invoke-request")
    params, envelope = init["params"], invoke["params"]
    tenant = UUID(int=1)
    for payload in (params["capability_grant"], params["connector_binding"], envelope):
        payload["tenant_id"] = str(tenant)
    if not effect:
        invoke["method"] = "resource.read"
        params["capability_manifest"].update(effect_class="read", maximum_freshness_ms=1000)
        manifest["operations"][0]["writes_provider_state"] = False
    manifest_hash = params["connector_manifest_sha256"] = envelope["connector_manifest_sha256"] = digest(manifest)
    attempt = fixture(kind + "-attempt")
    attempt.update(state="dispatch_authorized", request_sha256=digest(envelope), response_sha256=None,
                   connector_manifest_sha256=manifest_hash, capability_grant_id=envelope["capability_grant_id"],
                   credential_grant_id=envelope["credential_grant_id"], **{kind + "_attempt_id": str(UUID(int=2))})
    now = parse_utc_timestamp(attempt["created_at"])
    kwargs: dict[str, Any] = dict(tenant_id=tenant, initialize=ConnectorInitializeRequest.model_validate(init),
                  invoke=ConnectorInvokeRequest.model_validate(invoke), manifest=ConnectorManifest.model_validate(manifest),
                  observed_at=now, recorded_at=now, retention_until=now)
    if effect:
        project = project_action_chain_effect_result
        intent = fixture("effect-intent")
        intent.update(state="dispatch_authorized", idempotency_key=invoke["id"],
                      frozen_payload_sha256=envelope["request_payload_sha256"])
        attempt["dispatch_permit_sha256"] = "a" * 64
        kwargs.update(intent=EffectIntent.model_validate(intent), attempt=EffectAttempt.model_validate(attempt))
    else:
        project = project_action_chain_read_result
        kwargs.update(attempt=ReadAttempt.model_validate(attempt))

    if case == "success":
        success = fixture("connector-invoke-success")
        success["result"].update(request_sha256=digest(envelope), connector_manifest_sha256=manifest_hash)
        if not effect:
            outcome = fixture("connector-result-inline-null")["outcome"]
            outcome["payload"]["output_schema_sha256"] = manifest["operations"][0]["output_schema_sha256"]
            success["result"]["outcome"] = outcome
        result = ConnectorInvokeSuccess.model_validate(success)
        expected = "provider_accepted" if effect else "observed"
    elif case == "rpc":
        error = fixture("connector-error-response")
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
    assert projected.evidence.evidence_id == str(uuid5(UUID(int=2), "provider-evidence:v1"))
    assert projected.evidence.aggregate_type == f"action_chain_{kind}_attempt"
    if isinstance(projected, ProjectedActionChainEffectResult):
        if projected.receipt is not None:
            assert projected.intent.state == "provider_accepted"
            assert projected.receipt.receipt_id == str(uuid5(UUID(int=2), "receipt:v1"))
            assert projected.receipt.evidence_ref == projected.evidence.evidence_id
    elif projected.observation is not None:
        assert projected.observation.observation_id == str(uuid5(UUID(int=2), "observation:v1"))
        assert projected.observation.evidence_ref == projected.evidence.evidence_id
        assert projected.observation.trust == "untrusted_external"
    assert isinstance(projected, ProjectedActionChainEffectResult) == effect
    record = projected.receipt if isinstance(projected, ProjectedActionChainEffectResult) else projected.observation
    assert (record is not None) == (case == "success")
    has_response = case == "success" or (not effect and expected == "rejected")
    assert projected.attempt.response_sha256 == (digest(result) if has_response else None)
    if effect:
        # A byte-identical envelope is not authority for another intent or binding.
        for key in ("effect_intent_id", "connector_binding_id", "capability_id"):
            other = kwargs["intent"].model_copy(update={key: "another:valid:id"})
            with pytest.raises(ValueError, match="another effect attempt"):
                project(result=result, **{**kwargs, "intent": other})
        assert calls == [result]
    # Rebuilding from the authorized snapshot is deterministic. A terminal
    # attempt (including a transport timeout with no response hash) is closed.
    assert project(result=result, **kwargs) == projected
    with pytest.raises(ValueError, match="dispatch-authorized"):
        project(result=result, **{**kwargs, "attempt": projected.attempt})
    with pytest.raises(ValueError, match="evidence digest"):
        exchange.provider_evidence(
            tenant, kwargs["attempt"], result, now, now, result_sha256="0" * 64,
        )
    if case == "invoke_external_io_possible":
        if isinstance(projected, ProjectedActionChainEffectResult):
            assert projected.intent.state == "ambiguous"
            assert projected.attempt.dispatch_permit_sha256 == attempt["dispatch_permit_sha256"]
            assert projected.receipt is None
        with pytest.raises(ValueError, match="I/O phase"):
            project(result=result.model_copy(update={"failure_class": "internal_failure"}), **kwargs)
        with pytest.raises(ValueError, match="automatic_resend_permitted"):
            project(result=result.model_copy(update={"automatic_resend_permitted": True}), **kwargs)
    if case == "success":
        success["result"]["completed_at"] = envelope["deadline"]
        with pytest.raises(ValueError, match="outside the host observation window"):
            project(result=ConnectorInvokeSuccess.model_validate(success), **kwargs)
    else:
        with pytest.raises(ValueError, match="another .*exchange|other canonical request bytes"):
            project(result=result.model_copy(update={"request_sha256": "c" * 64}), **kwargs)
