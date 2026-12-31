"""Purely project one sealed connector result into durable action-chain contracts."""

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

    return engine().action_project_result(
        tenant_id, attempt, initialize, invoke, manifest, result,
        observed_at, recorded_at, retention_until, None,
    )


__all__ = [
    "ProjectedActionChainReadResult",
    "ProviderReadResult",
    "project_action_chain_read_result",
]
