"""Append-only PostgreSQL repository for bounded durable goals."""

from __future__ import annotations

from datetime import datetime
import re

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    external_timeline_scope,
    PostgresOperationalTimeline,
    TimelineEvent,
    operational_events,
)
from eva.application.durable_goals import (
    DurableGoalError,
    DurableGoalSpec,
    DurableGoalState,
    GoalArtifact,
    GoalEvidence,
)
from eva.application.task_runtime import engine as task_engine
from eva.contracts.canonical_json import canonical_sha256


class PostgresDurableGoalStore:
    def __init__(
        self, engine: sa.Engine, *, tenant_id: str, installation_id: str
    ) -> None:
        self._timeline = PostgresOperationalTimeline(
            engine,
            external_timeline_scope(
                tenant_id, installation_id, "durable goal store scope is required"
            ),
        )

    @staticmethod
    def _thread_id(goal_id: str, owner_id: str) -> str:
        return "goal:" + canonical_sha256({"goal_id": goal_id, "owner_id": owner_id})

    @staticmethod
    def _slot_thread(slot_id):
        return "document-slot:" + canonical_sha256({"slot_id": slot_id})

    def _document_claim(self, thread, events) -> dict:
        return task_engine().goal_claim(self, thread, events)

    def document_slot(self, slot_id: str) -> dict | None:
        thread = self._slot_thread(slot_id)
        events = self._timeline.events(thread)
        return self._document_claim(thread, events) if events else None

    def document_claims(self, *, after: str = "", limit: int = 100) -> tuple[tuple[str, dict], ...]:
        """Keyset-page immutable claims within this store's installation scope."""
        if (not isinstance(after, str) or (after and re.fullmatch(r"document-slot:[0-9a-f]{64}", after) is None)
                or type(limit) is not int or not 1 <= limit <= 100):
            raise DurableGoalError("document claim page is invalid")
        timeline = self._timeline
        table = operational_events
        query = sa.select(table.c.thread_id).where(
            table.c.tenant_id == timeline._scope_value.tenant_id,
            table.c.installation_id == timeline._scope_value.installation_id,
            table.c.event_type == "DOCUMENT_SLOT_CLAIMED", table.c.sequence == 1,
            table.c.thread_id > after,
        ).order_by(table.c.thread_id).limit(limit)
        with timeline._engine.begin() as connection:
            timeline._scope(connection)
            page = connection.execute(query).all()
            if not page:
                return ()
            # Include every event of the selected slots. A second event must
            # still invalidate the claim even when it has a different type.
            histories = timeline._event_groups(connection, (row.thread_id for row in page))
        return tuple((row.thread_id, self._document_claim(row.thread_id, histories[row.thread_id]))
                     for row in page)

    def claim_document_slot(self, slot_id: str, payload: dict, *, at: datetime) -> dict:
        """One immutable assignment per host slot, no deploy/release/reset/reuse path."""
        thread = self._slot_thread(slot_id)
        try:
            self._timeline.create_thread(thread_id=thread,
                checkpoint_id=f"checkpoint:{thread}:claimed", occurred_at=at,
                data=payload, event_type="DOCUMENT_SLOT_CLAIMED", phase="document_slot_claimed",
                status="completed", operation_id=payload["task_id"])
        except CheckpointConflict:
            events = self._timeline.events(thread)
            if not events:
                raise DurableGoalError("document slot conflict without durable claim")
            return self._document_claim(thread, events)
        return payload

    def admit(self, goal: DurableGoalSpec) -> str:
        thread_id = self._thread_id(goal.goal_id, goal.owner_id)
        try:
            self._timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"checkpoint:{thread_id}:admitted",
                occurred_at=goal.created_at,
                data=goal.to_payload(),
                event_type="GOAL_ADMITTED",
                phase="goal_admitted",
                status="active",
                operation_id=goal.goal_id,
            )
        except CheckpointConflict:
            durable = self.state(goal.goal_id, goal.owner_id)
            if durable is None or durable.spec != goal:
                raise DurableGoalError("durable goal identity collision") from None
            return "already_admitted"
        return "admitted"

    def state(self, goal_id: str, owner_id: str) -> DurableGoalState | None:
        return task_engine().goal_state(self._timeline.events(self._thread_id(goal_id, owner_id)))

    def document_plan_binding(self, goal: DurableGoalSpec) -> tuple[str, str] | None:
        return task_engine().goal_binding(goal, self._events(goal))

    def bind_document_plan(
        self, goal: DurableGoalSpec, plan_sha256: str, authority_configuration_sha256: str
    ) -> str:
        return self._change(goal, "bind", plan_sha256, authority_configuration_sha256)

    def waiting(
        self, *, observed_before: datetime, limit: int = 32
    ) -> tuple[DurableGoalSpec, ...]:
        checkpoints = self._timeline.list_checkpoints(
            thread_prefix="goal:",
            statuses=("active", "failed"),
            updated_before=observed_before,
            limit=limit,
        )
        goals: list[DurableGoalSpec] = []
        ordered = tuple(reversed(checkpoints))
        for start in range(0, len(ordered), 32):
            page = ordered[start:start + 32]
            histories = self._timeline.grouped_events(page)
            goals.extend(task_engine().goal_waiting(self, page, histories))
        return tuple(goals)

    def record_worker_failure(
        self, goal: DurableGoalSpec, error_text: str, at: datetime
    ) -> str:
        if not error_text.strip():
            raise ValueError("durable goal worker error is empty")
        events = self._events(goal)
        task_engine().goal_change(goal, events, "recovery", None, None, None)
        thread_id = self._thread_id(goal.goal_id, goal.owner_id)
        # Recovery checks the current checkpoint against this observed revision.
        result = self._timeline.record_recovery_failure(
            thread_id=thread_id,
            expected_revision=len(events),
            checkpoint_id=f"checkpoint:{thread_id}:recovery-{len(events) + 1}",
            operation_id=goal.goal_id,
            error_text=error_text[:1000],
            occurred_at=at,
        )
        if result.status == "needs_help":
            self.mark_needs_help(
                goal,
                "Dezelfde uitvoeringsfout blokkeerde dit doel drie keer; "
                "menselijke hulp is nodig.",
                at,
            )
            return "needs_help"
        return "retryable_failure"

    def schedule_wake(self, goal: DurableGoalSpec) -> str:
        return self._change(goal, "schedule")

    def record_wake(self, goal: DurableGoalSpec, evidence: GoalEvidence) -> str:
        return self._change(goal, "wake", evidence)

    def record_pivot(self, goal: DurableGoalSpec, instruction: str) -> str:
        return self._change(goal, "pivot", instruction)

    def prepare_effect(self, goal: DurableGoalSpec, instruction: str) -> str:
        return self._change(goal, "prepare_effect", instruction)

    def record_effect(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return self._change(goal, "effect", artifact)

    def prepare_followup(self, goal: DurableGoalSpec) -> str:
        return self._change(goal, "prepare_followup")

    def reserve_effect_dispatch(self, goal: DurableGoalSpec, *, followup: bool) -> str:
        return self._change(goal, "reserve", followup)

    def record_followup(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return self._change(goal, "followup", artifact)

    def prepare_delivery(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return self._change(goal, "prepare_delivery", artifact)

    def record_delivery(
        self,
        goal: DurableGoalSpec,
        artifact: GoalArtifact,
        status: str,
        reason: str | None,
    ) -> str:
        return self._change(goal, "delivery", artifact, status, reason)

    def cancel(
        self, goal_id: str, owner_id: str, reason: str, at: datetime
    ) -> str:
        if not reason.strip() or len(reason) > 240:
            raise ValueError("durable goal cancellation reason is invalid")
        events = self._timeline.events(self._thread_id(goal_id, owner_id))
        state = task_engine().goal_state(events)
        if state is None:
            raise DurableGoalError("durable goal does not exist")
        if state.spec.goal_id != goal_id or state.spec.owner_id != owner_id:
            raise DurableGoalError("durable goal does not match admission")
        return self._apply(state.spec, events, "cancel", reason, at)

    def mark_needs_help(
        self, goal: DurableGoalSpec, reason: str, at: datetime
    ) -> str:
        if not reason.strip() or len(reason) > 600:
            raise ValueError("durable goal blocker reason is invalid")
        return self._change(goal, "help", reason, at)

    def _change(self, goal: DurableGoalSpec, action: str, arg: object = None,
                aux: object = None, reason: str | None = None) -> str:
        return self._apply(goal, self._events(goal), action, arg, aux, reason)

    def _apply(self, goal: DurableGoalSpec, events: tuple[TimelineEvent, ...], action: str,
               arg: object, aux: object, reason: str | None = None) -> str:
        result, write = task_engine().goal_change(goal, events, action, arg, aux, reason)
        if write is not None:
            self._append(goal, events, **write)
        return result

    def _events(self, goal: DurableGoalSpec) -> tuple[TimelineEvent, ...]:
        events = self._timeline.events(self._thread_id(goal.goal_id, goal.owner_id))
        if (not events or events[0].event_type != "GOAL_ADMITTED"
                or DurableGoalSpec.from_payload(self._data(events[0])) != goal):
            raise DurableGoalError("durable goal does not match admission")
        return events

    def _append(
        self,
        goal: DurableGoalSpec,
        events: tuple[TimelineEvent, ...],
        *,
        event_type: str,
        phase: str,
        status: str,
        occurred_at: datetime,
        suffix: str,
        data: dict[str, object],
    ) -> None:
        thread_id = self._thread_id(goal.goal_id, goal.owner_id)
        # Compare the live cursor to the exact history used by the decision.
        # Reading a newer history here could let a stale worker adopt its revision.
        state = self._timeline.load(thread_id)
        if state.revision != len(events):
            raise DurableGoalError("durable goal update raced another worker")
        try:
            self._timeline.transition(
                thread_id=thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"checkpoint:{thread_id}:{suffix}",
                occurred_at=occurred_at,
                data=data,
                event_type=event_type,
                phase=phase,
                status=status,
                operation_id=goal.goal_id,
                deadline=goal.wake.deadline,
            )
        except CheckpointConflict as error:
            raise DurableGoalError("durable goal update raced another worker") from error

    @staticmethod
    def _data(event: TimelineEvent) -> dict[str, object]:
        data = event.payload.get("data")
        if not isinstance(data, dict):
            raise DurableGoalError("durable goal event data is malformed")
        return data


__all__ = ["PostgresDurableGoalStore"]
