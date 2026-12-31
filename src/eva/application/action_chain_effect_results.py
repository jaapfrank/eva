"""Purely project one effect-provider result without claiming physical success."""

from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeAlias
from uuid import UUID

from eva.application.action_chain_exchange import ProviderResult
from eva.application.task_runtime import engine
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

    return engine().action_project_result(
        tenant_id, attempt, initialize, invoke, manifest, result,
        observed_at, recorded_at, retention_until, intent,
    )


__all__ = [
    "ProjectedActionChainEffectResult",
    "ProviderEffectResult",
    "project_action_chain_effect_result",
]
