"""Purely project one sealed connector result into durable action-chain contracts."""

from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeAlias
from uuid import UUID, uuid5

from eva.application.action_chain_exchange import (
    ProviderResult,
    ValidatedExchange,
    provider_evidence,
    validate_exchange,
)
from eva.contracts.timestamps import format_utc_timestamp as _format_timestamp
from eva.contracts.timestamps import parse_utc_timestamp as _parse_timestamp
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.connector import (
    ConnectorManifest,
    InlinePayload,
    ReadbackResult,
    ReadOk,
)
from eva.contracts.connector_rpc import (
    ConnectorInitializeRequest,
    ConnectorInvokeRequest,
)
from eva.contracts.evidence import EvidenceEnvelopeV2
from eva.contracts.execution import ReadAttempt, ReadObservation


ProviderReadResult: TypeAlias = ProviderResult
TerminalReadState: TypeAlias = Literal[
    "observed", "ambiguous", "rejected", "rate_limited"
]


@dataclass(frozen=True, slots=True)
class ProjectedActionChainReadResult:
    """Closed contracts ready for one atomic PostgreSQL result transaction."""

    attempt: ReadAttempt
    evidence: EvidenceEnvelopeV2
    observation: ReadObservation | None
    provider_result: ProviderReadResult
    provider_result_sha256: str


def project_action_chain_read_result(
    *,
    tenant_id: UUID,
    attempt: ReadAttempt,
    initialize: ConnectorInitializeRequest,
    invoke: ConnectorInvokeRequest,
    manifest: ConnectorManifest,
    result: ProviderReadResult,
    observed_at: datetime,
    recorded_at: datetime,
    retention_until: datetime,
) -> ProjectedActionChainReadResult:
    """Revalidate and bind a provider result without writing or retrying anything."""

    exchange = validate_exchange(
        tenant_id=tenant_id, attempt=attempt, initialize=initialize, invoke=invoke,
        manifest=manifest, result=result, observed_at=observed_at, recorded_at=recorded_at,
        retention_until=retention_until,
    )
    state, response_sha256, read_ok, retrieved_at = _classify_result(
        exchange, invoke, observed_at,
    )
    evidence_id, evidence = provider_evidence(
        tenant_id, attempt, result, recorded_at, retention_until,
        result_sha256=exchange.result_sha256,
    )
    terminal_attempt = attempt.model_copy(
        update={"state": state, "response_sha256": response_sha256}
    )
    observation = (
        None
        if read_ok is None
        else _build_observation(
            attempt=terminal_attempt,
            outcome=read_ok,
            retrieved_at=retrieved_at,
            evidence_id=evidence_id,
            observed_at=observed_at,
        )
    )
    return ProjectedActionChainReadResult(
        attempt=terminal_attempt,
        evidence=evidence,
        observation=observation,
        provider_result=result,
        provider_result_sha256=exchange.result_sha256,
    )


def _classify_result(
    exchange: ValidatedExchange, invoke: ConnectorInvokeRequest, observed_at: datetime,
) -> tuple[TerminalReadState, str | None, ReadOk | ReadbackResult | None, datetime]:
    outcome = exchange.outcome
    if isinstance(outcome, ReadOk):
        if outcome.payload.output_schema_sha256 != exchange.output_schema_sha256:
            raise ValueError("provider result uses another output schema")
        retrieved_at = _parse_timestamp(outcome.retrieved_at)
        if not observed_at <= retrieved_at <= exchange.completed_at:
            raise ValueError("provider retrieval is outside the host/completion window")
        return "observed", exchange.result_sha256, outcome, retrieved_at
    if isinstance(outcome, ReadbackResult):
        request_payload = invoke.params.request_payload
        payload = outcome.payload
        if (
            invoke.method != "effect.readback"
            or not isinstance(request_payload, dict)
            or outcome.idempotency_key != request_payload.get("idempotencyKey")
            or outcome.request_sha256 != request_payload.get("requestSha256")
            or outcome.provider_resource_id != request_payload.get("providerResourceId")
        ):
            raise ValueError("provider readback binds another effect request")
        readback_at = _parse_timestamp(outcome.observed_at)
        if not observed_at <= readback_at <= exchange.completed_at:
            raise ValueError("provider readback is outside the host/completion window")
        if payload is not None and payload.output_schema_sha256 != exchange.output_schema_sha256:
            raise ValueError("provider readback uses another output schema")
        return "observed", exchange.result_sha256, outcome, readback_at
    if exchange.kind == "rate_limited":
        return "rate_limited", exchange.result_sha256, None, observed_at
    if exchange.kind == "ambiguous_transport":
        return "ambiguous", None, None, observed_at
    if exchange.kind in {"definitive_reject", "transient_read_failure", "policy_denied", "internal_failure"}:
        return "rejected", exchange.result_sha256, None, observed_at
    raise ValueError("provider result is not a business-read outcome")


def _build_observation(
    *,
    attempt: ReadAttempt,
    outcome: ReadOk | ReadbackResult,
    evidence_id: UUID,
    observed_at: datetime,
    retrieved_at: datetime,
) -> ReadObservation:
    if isinstance(outcome, ReadOk):
        normalized_value = _normalized_payload(outcome.payload)
        response_sha256 = outcome.response_sha256
    else:
        normalized_value = {
            "idempotencyKey": outcome.idempotency_key,
            "matchStatus": outcome.match_status,
            "payload": (
                None
                if outcome.payload is None
                else _normalized_payload(outcome.payload)
            ),
            "requestSha256": outcome.request_sha256,
        }
        response_sha256 = canonical_sha256(outcome)
    return ReadObservation.model_validate(
        {
            "schema_version": 1,
            "contract": "ReadObservation/v1",
            "observation_id": str(
                uuid5(UUID(attempt.read_attempt_id), "observation:v1")
            ),
            "read_intent_id": attempt.read_intent_id,
            "read_attempt_id": attempt.read_attempt_id,
            "provider_resource_id": outcome.provider_resource_id,
            "retrieved_at": _format_timestamp(retrieved_at),
            "observed_at": _format_timestamp(observed_at),
            "normalized_value": normalized_value,
            "response_sha256": response_sha256,
            "trust": "untrusted_external",
            "evidence_ref": str(evidence_id),
        }
    )


def _normalized_payload(payload: object) -> object:
    if isinstance(payload, InlinePayload):
        return payload.normalized_payload
    object_handle = getattr(payload, "object_handle", None)
    if object_handle is None:
        raise ValueError("provider read payload is not typed")
    return object_handle.model_dump(mode="json")


__all__ = [
    "ProjectedActionChainReadResult",
    "ProviderReadResult",
    "project_action_chain_read_result",
]
