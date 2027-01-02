"""Purely project one sealed connector result into durable action-chain contracts."""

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
from eva.contracts.execution import ReadAttempt, ReadObservation
from eva.contracts.timestamps import format_utc_timestamp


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

    updates, _, record, evidence = project_exchange(
        tenant_id=tenant_id, attempt=attempt, initialize=initialize, invoke=invoke,
        manifest=manifest, result=result, observed_at=observed_at, recorded_at=recorded_at,
        retention_until=retention_until,
    )
    terminal_attempt = ReadAttempt.model_validate({**attempt.model_dump(mode="json"), **updates})
    observation = None
    if record is not None:
        observation = ReadObservation.model_validate({
            **record,
            "schema_version": 1,
            "contract": "ReadObservation/v1",
            "observation_id": str(uuid5(UUID(attempt.read_attempt_id), "observation:v1")),
            "read_intent_id": attempt.read_intent_id,
            "read_attempt_id": attempt.read_attempt_id,
            "observed_at": format_utc_timestamp(observed_at),
            "trust": "untrusted_external",
            "evidence_ref": evidence.evidence_id,
        })
    return ProjectedActionChainReadResult(
        attempt=terminal_attempt,
        evidence=evidence,
        observation=observation,
        provider_result=result,
        provider_result_sha256=evidence.subject_payload_sha256,
    )


__all__ = [
    "ProjectedActionChainReadResult",
    "ProviderReadResult",
    "project_action_chain_read_result",
]
