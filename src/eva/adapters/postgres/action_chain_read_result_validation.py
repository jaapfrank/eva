"""Reload validation for a terminal action-chain provider-read projection."""

from __future__ import annotations
from eva.contracts.timestamps import parse_utc_timestamp as _parse_timestamp

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.action_chain_validation_common import (
    select_scoped,
    parse_provider_result,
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
evidence_envelopes = metadata.tables["eva_evidence.evidence_envelopes"]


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
        result = parse_provider_result(
            current_event_data.get("provider_result"), kind="read"
        )
        call_started_at = _parse_timestamp(
            str(current_event_data.get("provider_call_started_at"))
        )
        observed_at = _parse_timestamp(
            str(current_event_data.get("provider_result_observed_at"))
        )
        recorded_at = _parse_timestamp(
            str(current_event_data.get("provider_result_recorded_at"))
        )
        if not call_started_at <= observed_at <= recorded_at:
            raise ValueError("provider result times are outside the call window")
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
    row = connection.execute(
        select_scoped(evidence_envelopes, scope).where(
            evidence_envelopes.c.evidence_id == UUID(evidence.evidence_id),
        )
    ).one_or_none()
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
