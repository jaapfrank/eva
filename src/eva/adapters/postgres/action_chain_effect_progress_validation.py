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
    advance_context,
    validated_released_step_ids,
)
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

    by_id = {row.plan_step_id: row for row in step_rows}
    logical_by_id = {row.plan_step_id: row.logical_step_key for row in step_rows}
    completed = {
        row.plan_step_id: row
        for row in step_rows
        if row.effect_class == "effect" and row.state == "succeeded"
    }
    root_thread_id = action_chain_thread_id(plan)
    events = release_events(connection, scope, root_thread_id, "effect")
    if len(events) != len(completed):
        raise corrupt("succeeded effect advance cardinality differs")

    released_union: set[UUID] = set()
    context_by_sequence: dict[int, dict[str, object]] = {}
    seen: set[UUID] = set()
    for event in events:
        context = advance_context(
            "effect", event,
            plan_id=plan_id,
            plan=plan,
            root_thread_id=root_thread_id,
            corrupt=corrupt,
        )
        try:
            effect_step_id = UUID(str(context["effect_step_id"]))
        except (KeyError, TypeError, ValueError) as error:
            raise corrupt("effect advance step identity is invalid") from error
        row = completed.get(effect_step_id)
        if row is None or effect_step_id in seen:
            raise corrupt("effect advance refers to another or duplicate step")
        seen.add(effect_step_id)
        child = connection.execute(
            select_scoped(operational_events, scope).where(
                operational_events.c.thread_id
                == action_chain_step_operation_id(plan, logical_by_id[effect_step_id]),
                operational_events.c.event_type == "STATE_VERIFIED",
            )
        ).one_or_none()
        if (
            child is None
            or child.occurred_at != event.occurred_at
            or child.payload.get("data") != context
            or row.updated_at != event.occurred_at
            or context.get("effect_intent_id") != str(row.effect_intent_id)
            or context.get("effect_outcome_ref") != row.outcome_ref
        ):
            raise corrupt("effect advance proof timeline differs")
        released = validated_released_step_ids(
            source_step_id=row.plan_step_id,
            by_id=by_id,
            context=context,
            event_time=event.occurred_at,
            kind="effect",
            corrupt=corrupt,
        )
        released_union.update(released)
        context_by_sequence[int(event.sequence)] = context

    latest = connection.execute(
        latest_event(scope, root_thread_id)
    ).one()
    if latest.event_type != "ACTION_CHAIN_EFFECT_DEPENDENCIES_RELEASED":
        return None, released_union
    current = root_current.get("transition_context")
    expected = context_by_sequence.get(int(latest.sequence))
    if not isinstance(current, dict) or current != expected:
        raise corrupt("current effect advance context differs")
    return expected, released_union


__all__ = ["validate_action_chain_effect_advances"]
