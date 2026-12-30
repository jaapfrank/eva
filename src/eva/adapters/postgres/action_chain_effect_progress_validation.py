"""Reload validation for proof-driven effect completion and dependency release."""

from __future__ import annotations

from typing import Any, Sequence
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import TimelineScope, operational_events
from eva.adapters.postgres.action_chain_validation_common import (
    latest_event,
    select_scoped,
    release_events,
)
from eva.application.task_runtime import engine as _native
from eva.application.action_chain import (
    action_chain_step_operation_id,
    action_chain_thread_id,
)
from eva.contracts.planning import ValidatedPlan


def validate_action_chain_effect_advances(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan_id: UUID,
    plan: ValidatedPlan,
    step_rows: Sequence[sa.Row],
    root_current: dict[str, Any],
    corrupt: type[RuntimeError],
) -> tuple[dict[str, object] | None, set[UUID]]:
    """Require each succeeded effect to own one exact root transition."""

    thread = action_chain_thread_id(plan)

    def verify(row, context, at):
        child = connection.execute(
            select_scoped(operational_events, scope).where(
                operational_events.c.thread_id == action_chain_step_operation_id(plan, row.logical_step_key),
                operational_events.c.event_type == "STATE_VERIFIED",
            )
        ).one_or_none()
        if (
            child is None
            or child.occurred_at != at
            or child.payload.get("data") != context
            or row.updated_at != at
            or context.get("effect_intent_id") != str(row.effect_intent_id)
            or context.get("effect_outcome_ref") != row.outcome_ref
        ):
            raise corrupt("effect advance proof timeline differs")

    return _native().journal_advances(
        "effect", plan_id, plan, thread, step_rows, release_events(connection, scope, thread, "effect"),
        verify, lambda: connection.execute(latest_event(scope, thread)).one(),
        root_current, None, corrupt,
    )


__all__ = ["validate_action_chain_effect_advances"]
