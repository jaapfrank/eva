"""Purely project one effect-provider result without claiming physical success."""

from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeAlias
from uuid import UUID, uuid5

from eva.application.action_chain_exchange import ProviderResult, project_exchange
from eva.contracts.connector import ConnectorManifest
from eva.contracts.connector_rpc import (
    ConnectorInitializeRequest,
    ConnectorInvokeRequest,
)
from eva.contracts.evidence import EvidenceEnvelopeV2
from eva.contracts.execution import EffectAttempt, EffectIntent, EffectReceipt


ProviderEffectResult: TypeAlias = ProviderResult
TerminalEffectAttemptState: TypeAlias = Literal[
    "provider_accepted",
    "definitive_reject",
    "ambiguous_transport",
    "rate_limited",
    "policy_denied",
    "internal_failure",
]
TerminalEffectIntentState: TypeAlias = Literal[
    "provider_accepted",
    "provider_rejected",
    "ambiguous",
    "waiting_breaker",
    "blocked",
]


@dataclass(frozen=True, slots=True)
class ProjectedActionChainEffectResult:
    """Closed provider evidence; readback and effect completion remain absent."""

    intent: EffectIntent
    attempt: EffectAttempt
    evidence: EvidenceEnvelopeV2
    receipt: EffectReceipt | None
    provider_result: ProviderEffectResult
    provider_result_sha256: str


def project_action_chain_effect_result(
    *,
    tenant_id: UUID,
    intent: EffectIntent,
    attempt: EffectAttempt,
    initialize: ConnectorInitializeRequest,
    invoke: ConnectorInvokeRequest,
    manifest: ConnectorManifest,
    result: ProviderEffectResult,
    observed_at: datetime,
    recorded_at: datetime,
    retention_until: datetime,
) -> ProjectedActionChainEffectResult:
    """Revalidate one claimed exchange and derive its durable terminal records."""

    updates, intent_state, record, evidence = project_exchange(
        intent=intent,
        tenant_id=tenant_id, attempt=attempt, initialize=initialize, invoke=invoke,
        manifest=manifest, result=result, observed_at=observed_at, recorded_at=recorded_at,
        retention_until=retention_until,
    )
    terminal_attempt = EffectAttempt.model_validate({**attempt.model_dump(mode="json"), **updates})
    terminal_intent = EffectIntent.model_validate({**intent.model_dump(mode="json"), "state": intent_state})
    receipt = None
    if record is not None:
        receipt = EffectReceipt.model_validate({
            **record,
            "schema_version": 1,
            "contract": "EffectReceipt/v1",
            "receipt_id": str(uuid5(UUID(attempt.effect_attempt_id), "receipt:v1")),
            "effect_intent_id": intent.effect_intent_id,
            "effect_attempt_id": attempt.effect_attempt_id,
            "request_payload_sha256": intent.frozen_payload_sha256,
            "evidence_ref": evidence.evidence_id,
        })
    return ProjectedActionChainEffectResult(
        intent=terminal_intent,
        attempt=terminal_attempt,
        evidence=evidence,
        receipt=receipt,
        provider_result=result,
        provider_result_sha256=evidence.subject_payload_sha256,
    )


__all__ = [
    "ProjectedActionChainEffectResult",
    "ProviderEffectResult",
    "project_action_chain_effect_result",
]
