"""Bindings and immutable evidence shared by action-chain reads and effects."""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256 as canonical_sha256
from eva.contracts.connector import ConnectorManifest, ConnectorOutcome
from eva.contracts.connector_rpc import (
    ConnectorErrorResponse, ConnectorInitializeRequest, ConnectorInvokeRequest,
    ConnectorInvokeSuccess, ConnectorProtocolFailure,
)
from eva.contracts.evidence import EvidenceEnvelopeV2
from eva.contracts.execution import EffectAttempt, EffectIntent, ReadAttempt

ProviderResult = ConnectorInvokeSuccess | ConnectorErrorResponse | ConnectorProtocolFailure


def required_read_method(operation: str) -> str:
    return engine().action_read_method(operation)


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
    return engine().action_validate_exchange(
        tenant_id, attempt, initialize, invoke, manifest, result,
        observed_at, recorded_at, retention_until, intent,
    )


def provider_evidence(
    tenant_id: UUID, attempt: ReadAttempt | EffectAttempt, result: ProviderResult,
    recorded_at: datetime, retention_until: datetime, *, result_sha256: str,
) -> tuple[UUID, EvidenceEnvelopeV2]:
    return engine().action_provider_evidence(
        tenant_id, attempt, result, recorded_at, retention_until, result_sha256,
    )
