"""Reload validation for read-proof-driven action-chain step advances."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence
from uuid import UUID, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
)
from eva.adapters.postgres.action_chain_validation_common import (
    latest_event,
    select_scoped,
    release_events,
)
from eva.application.task_runtime import engine as _native
from eva.application.action_chain import action_chain_thread_id
from eva.contracts.execution import ReadAttempt, ReadObservation
from eva.contracts.planning import ValidatedPlan


read_attempts = metadata.tables["eva_effects.read_attempts"]
read_observations = metadata.tables["eva_effects.read_observations"]


def validate_action_chain_read_advances(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan_id: UUID,
    plan: ValidatedPlan,
    step_rows: Sequence[sa.Row],
    root_current: dict[str, Any],
    effect_released_step_ids: set[UUID] | None = None,
    corrupt: type[RuntimeError],
) -> dict[str, object] | None:
    """Require each succeeded read and released dependency to have one event."""

    thread = action_chain_thread_id(plan)

    def verify(row, context, at):
        _validate_read_proof(
            connection, scope, read_row=row, context=context, event_time=at, corrupt=corrupt,
        )

    current, _ = _native().journal_advances(
        "read", plan_id, plan, thread, step_rows, release_events(connection, scope, thread, "read"),
        verify, lambda: connection.execute(latest_event(scope, thread)).one(),
        root_current, effect_released_step_ids, corrupt,
    )
    return current


def _validate_read_proof(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    read_row: sa.Row,
    context: dict[str, object],
    event_time: datetime,
    corrupt: type[RuntimeError],
) -> None:
    attempt_id = uuid5(read_row.read_intent_id, "read-attempt:1")
    observation_id = uuid5(attempt_id, "observation:v1")
    attempt_row = connection.execute(
        select_scoped(read_attempts, scope).where(
            read_attempts.c.read_attempt_id == attempt_id,
        )
    ).one_or_none()
    observation_row = connection.execute(
        select_scoped(read_observations, scope).where(
            read_observations.c.observation_id == observation_id,
            read_observations.c.read_attempt_id == attempt_id,
        )
    ).one_or_none()
    try:
        attempt = ReadAttempt.model_validate(
            None if attempt_row is None else attempt_row.payload
        )
        observation = ReadObservation.model_validate(
            None if observation_row is None else observation_row.payload
        )
    except ValueError as error:
        raise corrupt("read advance proof payload is invalid") from error
    outcome_ref = f"read-observation:{observation_id}"
    expected_context = {
        "contract": "ActionChainReadAdvance/v1",
        "read_attempt_id": str(attempt_id),
        "read_intent_id": str(read_row.read_intent_id),
        "read_observation_id": str(observation_id),
        "read_outcome_ref": outcome_ref,
        "read_step_id": str(read_row.plan_step_id),
        "released_step_ids": context.get("released_step_ids"),
    }
    if (
        context != expected_context
        or attempt.state != "observed"
        or observation.read_attempt_id != str(attempt_id)
        or observation.read_intent_id != str(read_row.read_intent_id)
        or read_row.outcome_ref != outcome_ref
        or read_row.updated_at != event_time
        or attempt_row.updated_at > event_time
    ):
        raise corrupt("read advance proof binding differs")


__all__ = ["validate_action_chain_read_advances"]
