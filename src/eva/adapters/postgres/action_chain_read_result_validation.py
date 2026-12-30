"""Reload validation for a terminal action-chain provider-read projection."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.action_chain_validation_common import (
    select_scoped,
    provider_event,
    provider_evidence_row,
)
from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.application.task_runtime import engine as _native
from eva.contracts.connector import ConnectorManifest
from eva.contracts.connector_rpc import (
    ConnectorInitializeRequest,
    ConnectorInvokeRequest,
)
from eva.contracts.execution import ReadAttempt
from eva.application.action_chain_read_results import (
    ProjectedActionChainReadResult,
    project_action_chain_read_result,
)


read_observations = metadata.tables["eva_effects.read_observations"]


def validate_action_chain_read_terminal(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    authorized_attempt: ReadAttempt,
    initialize: ConnectorInitializeRequest,
    invoke: ConnectorInvokeRequest,
    attempt_row: sa.Row,
    current_event_data: dict[str, object],
    expected_event_data: dict[str, object],
    latest: sa.Row,
    checkpoint: sa.Row,
    retention_policy_id: str,
    retention_until: datetime,
    corrupt: type[RuntimeError],
) -> None:
    """Reproject stored provider bytes and require exact rows and timeline bytes."""

    try:
        manifest = ConnectorManifest.model_validate(
            current_event_data.get("connector_manifest")
        )
        result, observed_at, recorded_at = provider_event(current_event_data, kind="read")
        projected = project_action_chain_read_result(
            tenant_id=scope.tenant_id,
            attempt=authorized_attempt,
            initialize=initialize,
            invoke=invoke,
            manifest=manifest,
            result=result,
            observed_at=observed_at,
            recorded_at=recorded_at,
            retention_until=retention_until,
        )
    except (TypeError, ValueError) as error:
        raise corrupt("terminal read provider projection is invalid") from error

    _native().journal_read_terminal(
        projected, manifest, result, observed_at, recorded_at, expected_event_data, current_event_data,
        attempt_row, latest, checkpoint, corrupt,
    )
    _validate_evidence(
        connection,
        scope,
        projected=projected,
        retention_policy_id=retention_policy_id,
        retention_until=retention_until,
        corrupt=corrupt,
    )


def _validate_evidence(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    projected: ProjectedActionChainReadResult,
    retention_policy_id: str,
    retention_until: datetime,
    corrupt: type[RuntimeError],
) -> None:
    evidence = projected.evidence
    row = provider_evidence_row(connection, scope, evidence.evidence_id)
    native = _native()
    native.journal_read_evidence(row, evidence, retention_policy_id, retention_until, corrupt)
    rows = connection.execute(
        select_scoped(read_observations, scope).where(
            read_observations.c.read_attempt_id
            == UUID(projected.attempt.read_attempt_id),
        )
    ).all()
    native.journal_read_observation(
        rows, projected.observation, retention_policy_id, retention_until, corrupt,
    )


__all__ = ["validate_action_chain_read_terminal"]
