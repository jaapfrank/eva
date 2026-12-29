"""Mutation checks for the native reload rules, without dispatching a connector."""
from types import SimpleNamespace as Row
from typing import Any
from uuid import UUID, uuid5

import pytest

from eva.adapters.postgres.action_chain_validation_common import (
    chain_dispatch,
    chain_provider_data,
)
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256 as digest
from eva.contracts.execution import (
    CapabilityManifest,
    ConnectorBinding,
    EffectAttempt,
    EffectIntent,
    ReadAttempt,
    ReadIntent,
)
from eva.contracts.timestamps import parse_utc_timestamp as parse

H = "a" * 64
NOW = "2026-07-07T10:00:00Z"
END = "2026-07-07T11:00:00Z"


@pytest.mark.parametrize("kind", ["read", "effect"])
def test_reload_binds_intent_authority_and_attempt(kind):
    effect = kind == "effect"
    step_id = UUID(int=1)
    intent_id = uuid5(step_id, f"{kind}-intent:v1")
    key = f"{kind}_intent_id"
    attempt_id = uuid5(intent_id, f"{kind}-attempt:1")
    scope = Row(tenant_id="tenant", installation_id="install")
    resource: dict[str, Any] = {"resource_type": "light", "resource_id": "lamp"}
    resource["scope_sha256"] = digest(resource)
    action = Row(arguments={}, resource="lamp")
    policy_hash = digest({})
    plan = Row(episode_id="episode", generation=1, deadline=END, policy_sha256=policy_hash)
    retention = dict(retention_policy_id="retain", retention_until=parse(END))
    plan_row = Row(episode_id="episode", **retention)
    stored = Row(plan_step_id=step_id, **{key: intent_id})
    descriptor = dict(input_schema_sha256=H, output_schema_sha256=H, proof_floor="proof")
    step = Row(kind=kind, operation="lamp.state", **descriptor)
    payload = digest(action.arguments)
    binding_id = UUID(int=2)
    extra = (
        dict(plan_step_id=str(step_id), connector_binding_id=str(binding_id), state="prepared",
             idempotency_key=f"action-chain:{intent_id}:effect:v1", proof_floor="proof",
             supersedes_effect_intent_id=None, frozen_payload_sha256=payload)
        if effect else dict(query_sha256=payload, maximum_attempts=2, purpose="business_read",
                            maximum_freshness_ms=10, effect_intent_id=None)
    )
    model = EffectIntent if effect else ReadIntent
    intent = model.model_validate({
        "schema_version": 1, "contract": f"{model.__name__}/v1", key: str(intent_id),
        "episode_id": "episode", "generation": 1, "operation": step.operation,
        "resource_scope": resource, "capability_id": "cap", "deadline": END, **extra,
    })
    row = Row(**intent.model_dump(mode="json"), **retention)
    setattr(row, key, intent_id)
    setattr(row, f"logical_{kind}_key", f"action-chain:{step_id}:{kind}")
    setattr(row, "frozen_payload_sha256" if effect else "query_sha256", bytes.fromhex(payload))
    row.created_at = row.updated_at = parse(NOW)
    row.deadline = parse(END)
    row.plan_step_id = step_id
    row.payload_sha256 = bytes.fromhex(digest(intent))
    row.connector_binding_id = binding_id
    row.policy_pack_sha256 = bytes.fromhex(policy_hash)
    row.resource_scope_sha256 = bytes.fromhex(resource["scope_sha256"])
    row.circuit_breaker_id = row.consent_grant_id = None
    native = engine()
    args = (effect, plan, plan_row, step, stored, action, intent, row, intent_id, payload, parse(NOW))
    assert native.chain_intent_matches(*args)
    row.generation += 1
    assert not native.chain_intent_matches(*args)
    row.generation -= 1

    binding = ConnectorBinding.model_validate(dict(
        schema_version=1, contract="ConnectorBinding/v1", binding_id=str(binding_id),
        installation_id="install", tenant_id="tenant", owner_principal_id="owner",
        provider_id="test", provider_account_id="account", provider_resource_id="lamp",
        confirmed_operations=[step.operation], confirmed_scopes=["light","required"],
        credential_reference="ref", verification_evidence_ref="proof", verified_at=NOW, status="verified",
    ))
    manifest = CapabilityManifest.model_validate(dict(
        schema_version=1, contract="CapabilityManifest/v1", capability_id="cap", connector_id="test",
        operation=step.operation, effect_class=kind, required_provider_scopes=["required"],
        maximum_freshness_ms=None if effect else 10, executable_sha256=H, sandbox_profile_sha256=H,
        **descriptor,
    ))
    binding_row = Row(**binding.model_dump(mode="json"), payload_sha256=bytes.fromhex(digest(binding)))
    binding_row.binding_id = binding_id
    pins = dict(state="active", operation=step.operation, capability_id="cap",
                executable_sha256=bytes.fromhex(H), sandbox_profile_sha256=bytes.fromhex(H))
    manifest_row = Row(**pins, connector_id="test", payload_sha256=bytes.fromhex(digest(manifest)))
    activation = Row(**pins, connector_binding_id=binding_id, scope=resource,
                     scope_sha256=row.resource_scope_sha256, policy_pack_sha256=row.policy_pack_sha256)
    policy = Row(state="current", payload={}, canonical_sha256=row.policy_pack_sha256,
                 payload_sha256=row.policy_pack_sha256)
    args = (effect,plan,step,intent,descriptor,activation,manifest,manifest_row,binding,binding_row,policy)
    assert native.chain_capability_matches(*args)
    activation.operation = "other"
    assert not native.chain_capability_matches(*args)
    activation.operation = step.operation
    policy.state = "retired"
    assert native.chain_capability_matches(*args) is not effect

    def uid(label):
        return str(uuid5(attempt_id, label + ":v1"))

    common = dict(schema_version=1, connector_binding_id=str(binding_id), issued_at=NOW, deadline=END)
    cap: dict[str, Any] = dict(**common, contract="CapabilityGrant/v1", grant_id=uid("capability-grant"),
               tenant_id="tenant", episode_id="episode", generation=1, capability_id="cap",
               operation=step.operation, resource_scope=resource, authorized_payload_sha256=payload,
               policy_sha256=policy_hash, nonce=uid("capability-nonce"))
    cred: dict[str, Any] = dict(**common, contract="CredentialGrant/v1", credential_grant_id=uid("credential-grant"),
                model_provider_profile_id=None, worker_id=f"connector-worker:{H}", executable_sha256=H,
                provider_scopes=["required"], secret_descriptor_id="ref", nonce=uid("credential-nonce"))
    attempt_model = EffectAttempt if effect else ReadAttempt
    attempt_data = {
        "schema_version":1, "contract":f"{attempt_model.__name__}/v1", f"{kind}_attempt_id":str(attempt_id),
        key:str(intent_id), "ordinal":1, "state":"dispatch_authorized", "capability_grant_id":cap["grant_id"],
        "credential_grant_id":cred["credential_grant_id"], "connector_manifest_sha256":H,
        "request_sha256":H, "response_sha256":None, "deadline":END, "created_at":NOW,
    }
    if effect:
        attempt_data.update(dispatch_permit_sha256=H,error_class="none")
    saved = Row(**retention, **{key:intent_id,f"{kind}_attempt_id":attempt_id}, payload=attempt_data,
                state="dispatch_authorized", ordinal=1, revision=1, created_at=parse(NOW),updated_at=parse(NOW),
                deadline=parse(END), connector_manifest_sha256=bytes.fromhex(H),response_sha256=None)
    for name,grant in (("capability",cap),("credential",cred)):
        setattr(saved,f"{name}_grant_id",UUID(uid(name+"-grant")))
        setattr(saved,f"{name}_grant_payload",grant)
        setattr(saved,f"{name}_grant_nonce",grant["nonce"])
        setattr(saved,f"{name}_grant_deadline",parse(END))
        setattr(saved,f"{name}_grant_sha256",bytes.fromhex(digest(grant)))
    for field in ("store_id","candidate_id","candidate_ciphertext_sha256","candidate_envelope_byte_length",
                  "candidate_temp_name_sha256","candidate_state"):
        setattr(saved,"object_"+field,None)
    doubles: tuple[Any, Any, Any] = (saved, scope, plan)
    if effect:
        attempt, dispatch = chain_dispatch(EffectAttempt, *doubles, intent, binding, {}, RuntimeError)
    else:
        attempt, dispatch = chain_dispatch(ReadAttempt, *doubles, intent, binding, {}, RuntimeError)
    attempt=attempt.model_copy(update={"request_sha256":dispatch.request_sha256})
    saved.request_sha256=bytes.fromhex(dispatch.request_sha256)
    saved.payload_sha256=bytes.fromhex(digest(attempt))
    args=(effect,scope,plan,intent,row,manifest,binding,attempt,saved,dispatch,"retain",parse(END),H if effect else None)
    assert native.chain_attempt_matches(*args)
    saved.credential_grant_nonce = "wrong"
    assert not native.chain_attempt_matches(*args)
    with pytest.raises(RuntimeError, match=f"authorized {kind} provider authority is invalid"):
        chain_provider_data({},step_id,attempt,dispatch,RuntimeError)
    profile = dict(provider_profile_revision=1, provider_registry_sha256=H, release_manifest_sha256=H,
                   release_provenance_sha256=H, release_verification_receipt_sha256=H)
    assert chain_provider_data(profile, step_id, attempt, dispatch, RuntimeError)["process_spec_sha256"] == H
    assert not native.chain_provider_valid(dict(profile, release_manifest_sha256=H.upper()))
    if effect:
        stored.state = "succeeded"
        stored.read_intent_id = None
        stored.revision = 3
        stored.created_at = stored.updated_at = parse(NOW)
        stored.outcome_ref = "effect-readback:proof"
        assert native.chain_effect_matches(step, stored, "succeeded", 3)
        stored.outcome_ref = "wrong"
        assert not native.chain_effect_matches(step, stored, "succeeded", 3)
