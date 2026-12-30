"""Corruption-sensitive reload validation for durable action-chain reads."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_read_result_validation import (
    validate_action_chain_read_terminal,
)
from eva.adapters.postgres.action_chain_validation_common import (
    chain_dispatch,
    chain_provider_data,
    latest_event,
    load_chain_intent,
    prepared_authority,
    select_scoped,
    validate_chain_preparation,
)
from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    operational_checkpoints,
)
from eva.application.action_chain import (
    action_chain_step_operation_id,
)
from eva.application.task_runtime import engine
from eva.contracts.execution import (
    CapabilityManifest,
    ConnectorBinding,
    ReadAttempt,
    ReadIntent,
)
from eva.contracts.planning import ModelDecision, ValidatedPlan

read_observations = metadata.tables["eva_effects.read_observations"]


def validate_action_chain_read(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan_id: UUID,
    plan: ValidatedPlan,
    decision: ModelDecision,
    authority_snapshot: dict[str, Any],
    plan_row: sa.Row,
    step: Any,
    stored: sa.Row,
    current_event_data: dict[str, Any],
    corrupt: type[RuntimeError],
) -> ReadAttempt | None:
    """Validate the prepared intent and its optional authorization fence."""

    intent_row, intent = load_chain_intent(connection, scope, stored, ReadIntent, corrupt)
    action, descriptor = prepared_authority(decision, authority_snapshot, step, "read", corrupt)
    prepared = validate_chain_preparation(
        connection, scope, plan_id, plan, plan_row, step, stored, action,
        descriptor, authority_snapshot, intent, intent_row, corrupt,
    )
    if not prepared.attempts:
        if current_event_data != prepared.event:
            raise corrupt("prepared read timeline binding differs")
        return None
    if len(prepared.attempts) != 1:
        raise corrupt("authorized read attempt cardinality differs")
    return validate_authorized_action_chain_read(
        connection,
        scope,
        plan=plan,
        intent=intent,
        intent_row=intent_row,
        action_arguments=action.arguments,
        manifest=prepared.manifest,
        binding=prepared.binding,
        capability_manifest_id=prepared.manifest_id,
        attempt_row=prepared.attempts[0],
        current_event_data=current_event_data,
        operation_id=action_chain_step_operation_id(plan, step.step_id),
        retention_policy_id=plan_row.retention_policy_id,
        retention_until=plan_row.retention_until,
        allow_terminal=True,
        corrupt=corrupt,
    )


def validate_authorized_action_chain_read(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan: ValidatedPlan,
    intent: ReadIntent,
    intent_row: sa.Row,
    action_arguments: dict[str, Any],
    manifest: CapabilityManifest,
    binding: ConnectorBinding,
    capability_manifest_id: UUID,
    attempt_row: sa.Row,
    current_event_data: dict[str, Any],
    operation_id: str,
    retention_policy_id: str,
    retention_until: datetime,
    allow_terminal: bool,
    corrupt: type[RuntimeError],
) -> ReadAttempt:
    attempt, dispatch = chain_dispatch(
        ReadAttempt, attempt_row, scope, plan, intent, binding, action_arguments, corrupt,
    )
    authorized_attempt = attempt.model_copy(
        update={"state": "dispatch_authorized", "response_sha256": None}
    )
    initialize, invoke = engine().journal_exchange(
        dispatch.attempt_id, intent, attempt, manifest, binding, dispatch.capability,
        dispatch.credential, dispatch.envelope, None,
    )
    if not engine().chain_attempt_matches(
        False, scope, plan, intent, intent_row, manifest, binding, attempt, attempt_row,
        dispatch,
        retention_policy_id, retention_until, None,
    ):
        raise corrupt("authorized read binding differs")
    if attempt.state == "dispatch_authorized" and connection.scalar(
        sa.select(sa.exists().where(
            read_observations.c.tenant_id == scope.tenant_id,
            read_observations.c.installation_id == scope.installation_id,
            read_observations.c.read_attempt_id == dispatch.attempt_id,
        ))
    ):
        raise corrupt("authorized undispatched read has an observation")
    provider = chain_provider_data(
        current_event_data, capability_manifest_id, attempt, dispatch, corrupt,
    )
    latest = connection.execute(
        latest_event(scope, operation_id)
    ).one()
    checkpoint = connection.execute(
        select_scoped(operational_checkpoints, scope).where(
            operational_checkpoints.c.thread_id == operation_id,
        )
    ).one()
    expected_event_data = engine().journal_read_stage(
        attempt, attempt_row, provider, authorized_attempt, current_event_data, latest,
        checkpoint, allow_terminal, corrupt,
    )
    if expected_event_data is not None:
        validate_action_chain_read_terminal(
            connection,
            scope,
            authorized_attempt=authorized_attempt,
            initialize=initialize,
            invoke=invoke,
            attempt_row=attempt_row,
            current_event_data=current_event_data,
            expected_event_data=expected_event_data,
            latest=latest,
            checkpoint=checkpoint,
            retention_policy_id=retention_policy_id,
            retention_until=retention_until,
            corrupt=corrupt,
        )
    return attempt


__all__ = [
    "validate_action_chain_read",
    "validate_authorized_action_chain_read",
]
