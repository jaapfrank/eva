"""Bindings and immutable evidence shared by action-chain reads and effects."""
from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID, uuid5

from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.connector import ConnectorManifest, ConnectorOutcome
from eva.contracts.connector_rpc import (
    ConnectorErrorResponse, ConnectorInitializeRequest, ConnectorInvokeRequest,
    ConnectorInvokeSuccess, ConnectorProtocolFailure,
)
from eva.contracts.evidence import EvidenceEnvelopeV2
from eva.contracts.execution import EffectAttempt, EffectIntent, ReadAttempt
from eva.contracts.timestamps import format_utc_timestamp as _format_timestamp
from eva.contracts.timestamps import parse_utc_timestamp as _parse_timestamp
from eva.contracts.timestamps import require_utc_second as _require_utc_second

ProviderResult = ConnectorInvokeSuccess | ConnectorErrorResponse | ConnectorProtocolFailure


def required_read_method(operation: str) -> str:
    return "effect.readback" if operation == "effect.readback" else "resource.read"


class ValidatedExchange(NamedTuple):
    """The bound provider outcome or supervisor failure, with one canonical digest."""

    result_sha256: str
    completed_at: datetime
    kind: str
    outcome: ConnectorOutcome | None
    output_schema_sha256: str


def validate_exchange(
    *, tenant_id: UUID, attempt: ReadAttempt | EffectAttempt,
    initialize: ConnectorInitializeRequest, invoke: ConnectorInvokeRequest,
    manifest: ConnectorManifest, result: ProviderResult,
    observed_at: datetime, recorded_at: datetime, retention_until: datetime,
    intent: EffectIntent | None = None,
) -> ValidatedExchange:
    kind = "read" if intent is None else "effect"
    if not isinstance(attempt, ReadAttempt if intent is None else EffectAttempt):
        raise ValueError("provider exchange has an inconsistent intent")
    if intent is not None and not isinstance(intent, EffectIntent):
        raise ValueError("provider exchange has an inconsistent intent")
    if not isinstance(result, (ConnectorInvokeSuccess, ConnectorErrorResponse, ConnectorProtocolFailure)):
        raise ValueError("provider exchange requires a typed result")
    for value, label in (
        (observed_at, "observed_at"),
        (recorded_at, "recorded_at"),
        (retention_until, "retention_until"),
    ):
        _require_utc_second(value, label)
    if intent is not None and intent.state != "dispatch_authorized":
        raise ValueError("effect result requires a dispatch-authorized intent")
    if attempt.state != "dispatch_authorized" or attempt.response_sha256 is not None:
        if intent is None:
            raise ValueError("provider result requires a dispatch-authorized read attempt")
        raise ValueError("effect result requires a dispatch-authorized attempt")
    if observed_at < _parse_timestamp(attempt.created_at):
        raise ValueError(f"provider observation precedes {kind} authorization")
    if recorded_at < observed_at:
        raise ValueError("provider result recording precedes observation")
    if retention_until < recorded_at:
        raise ValueError("provider result retention ends before recording")
    envelope = invoke.params
    params = initialize.params
    method = required_read_method(envelope.operation) if intent is None else "effect.execute"
    if (
        invoke.method != method
        or envelope.tenant_id != str(tenant_id)
        or (intent is not None and envelope.request_id != intent.idempotency_key)
        or canonical_sha256(envelope) != attempt.request_sha256
        or envelope.connector_manifest_sha256 != attempt.connector_manifest_sha256
        or envelope.capability_grant_id != attempt.capability_grant_id
        or envelope.credential_grant_id != attempt.credential_grant_id
        or envelope.deadline != attempt.deadline
        or (intent is not None and (
            envelope.operation != intent.operation
            or envelope.resource_scope != intent.resource_scope
            or envelope.request_payload_sha256 != intent.frozen_payload_sha256
        ))
        or envelope.correlation_id != params.correlation_id
        or envelope.connector_id != params.connector_id
        or envelope.connector_manifest_sha256 != params.connector_manifest_sha256
        or envelope.connector_binding_id != params.connector_binding.binding_id
        or envelope.capability_id != params.capability_grant.capability_id
        or envelope.operation != params.capability_grant.operation
        or envelope.resource_scope != params.capability_grant.resource_scope
        or envelope.request_payload_sha256
        != params.capability_grant.authorized_payload_sha256
        or params.capability_grant.grant_id != attempt.capability_grant_id
        or params.credential_grant.credential_grant_id != attempt.credential_grant_id
        or params.deadline != attempt.deadline
    ):
        raise ValueError(f"provider exchange binds another {kind} attempt")
    if canonical_sha256(manifest) != attempt.connector_manifest_sha256:
        raise ValueError(f"selected connector manifest differs from {kind} attempt")
    invoke.validate_against_initialize(initialize, manifest)
    operation = next(
        (item for item in manifest.operations if item.operation == envelope.operation),
        None,
    )
    if operation is None and intent is None:
        raise ValueError("read operation is absent from connector manifest")
    if operation is None or (intent is not None and not operation.writes_provider_state):
        raise ValueError("effect result requires a state-writing manifest operation")
    if isinstance(result, ConnectorInvokeSuccess):
        result.validate_against_request(invoke, manifest)
    result_sha256 = canonical_sha256(result)
    schema = operation.output_schema_sha256
    if isinstance(result, ConnectorInvokeSuccess):
        # The RPC contract already binds the ID, envelope hash, operation and manifest.
        response = result.result
        completed_at = _parse_timestamp(response.completed_at)
        if intent is None and completed_at > _parse_timestamp(envelope.deadline):
            raise ValueError("provider completion exceeds the read deadline")
        if not observed_at <= completed_at <= recorded_at:
            raise ValueError("provider completion is outside the host observation window")
        if response.request_sha256 != attempt.request_sha256:
            if intent is None:
                raise ValueError("provider success binds another read request")
            raise ValueError("provider result binds another effect request")
        return ValidatedExchange(result_sha256, completed_at, response.outcome.kind, response.outcome, schema)

    if isinstance(result, ConnectorErrorResponse):
        request = initialize if result.request_contract.endswith("InitializeRequest/v1") else invoke
        result.validate_against_request(
            request, external_io_may_have_started=result.error.external_io_possible,
        )
        failure = result.error.failure_class
    else:
        request = initialize if result.phase == "initialize" else invoke
        if (
            result.request_id != request.id
            or result.request_sha256 != canonical_sha256(request)
            or _parse_timestamp(result.observed_at) != observed_at
        ):
            if intent is None:
                raise ValueError("provider protocol failure binds another exchange")
            raise ValueError("provider protocol failure binds another effect exchange")
        failure = result.failure_class
    return ValidatedExchange(result_sha256, observed_at, failure, None, schema)


def provider_evidence(
    tenant_id: UUID, attempt: ReadAttempt | EffectAttempt, result: ProviderResult,
    recorded_at: datetime, retention_until: datetime, *, result_sha256: str,
) -> tuple[UUID, EvidenceEnvelopeV2]:
    if isinstance(attempt, EffectAttempt):
        kind, attempt_id = "effect", attempt.effect_attempt_id
    else:
        kind, attempt_id = "read", attempt.read_attempt_id
    evidence_id = uuid5(UUID(attempt_id), "provider-evidence:v1")
    evidence = EvidenceEnvelopeV2.model_validate(
        {
            "schema_version": 2,
            "contract": "EvidenceEnvelope/v2",
            "evidence_id": str(evidence_id),
            "tenant_id": str(tenant_id),
            "aggregate_type": f"action_chain_{kind}_attempt",
            "aggregate_id": attempt_id,
            "sequence": 1,
            "idempotency_key": "provider-result:v1",
            "producer": f"eva.action_chain.{kind}.executor",
            "subject_contract": result.contract,
            "subject_id": result.request_id if isinstance(result, ConnectorProtocolFailure) else result.id,
            "subject_payload_sha256": result_sha256,
            "object_ref_id": None,
            "object_sha256": None,
            "predecessor_sha256": None,
            "provenance_refs": [],
            "captured_at": _format_timestamp(recorded_at),
            "privacy_class": "confidential",
            "retention_until": _format_timestamp(retention_until),
        }
    )
    return evidence_id, evidence


def project_exchange(
    *, tenant_id: UUID, attempt: ReadAttempt | EffectAttempt,
    initialize: ConnectorInitializeRequest, invoke: ConnectorInvokeRequest,
    manifest: ConnectorManifest, result: ProviderResult,
    observed_at: datetime, recorded_at: datetime, retention_until: datetime,
    intent: EffectIntent | None = None,
) -> tuple[dict[str, Any], str | None, dict[str, Any] | None, EvidenceEnvelopeV2]:
    """Bind the RPC once, then derive terminal fields and evidence from the same digest."""
    exchange = validate_exchange(
        tenant_id=tenant_id, attempt=attempt, initialize=initialize, invoke=invoke,
        manifest=manifest, result=result, observed_at=observed_at, recorded_at=recorded_at,
        retention_until=retention_until, intent=intent,
    )
    updates, intent_state, record = engine().chain_result(exchange, attempt, invoke, observed_at)
    _, evidence = provider_evidence(
        tenant_id, attempt, result, recorded_at, retention_until,
        result_sha256=exchange.result_sha256,
    )
    return updates, intent_state, record, evidence
