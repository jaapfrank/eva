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
    DurableGoalWorker,
    GoalArtifact,
    GoalEvidence,
)
from eva.application.task_runtime import engine as task_engine
from eva.contracts.canonical_json import canonical_sha256, is_lowercase_sha256


_TERMINAL_EVENTS = {
    "GOAL_CANCELLED",
    "GOAL_COMPLETED",
    "GOAL_DELIVERY_FAILED",
    "GOAL_NEEDS_HELP",
}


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

    def _document_claim(self, thread, events):
        if not events:
            return None
        if len(events) != 1 or events[0].event_type != "DOCUMENT_SLOT_CLAIMED":
            raise DurableGoalError("document slot journal differs")
        claim = dict(self._data(events[0]))
        expected = self._slot_thread(claim.get("slot_id"))
        if expected != thread or events[0].operation_id != claim.get("task_id"):
            raise DurableGoalError("document claim identity differs")
        return claim

    def document_slot(self, slot_id: str) -> dict | None:
        thread = self._slot_thread(slot_id)
        return self._document_claim(thread, self._timeline.events(thread))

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
            histories = timeline._event_groups(connection, page)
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
            existing = self._document_claim(thread, self._timeline.events(thread))
            if existing is None:
                raise DurableGoalError("document slot conflict without durable claim")
            return existing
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
        return self._plan_binding(goal, self._events(goal))

    @staticmethod
    def _plan_digest(value: object) -> str:
        if not isinstance(value, str) or not is_lowercase_sha256(value):
            raise DurableGoalError("document plan digest is invalid")
        return value

    def _plan_binding(self, goal, events):
        event = self._last(events, "GOAL_DOCUMENT_PLAN_BOUND")
        if event is None:
            return None
        data = self._data(event)
        if set(data) != {"goal_sha256", "plan_sha256", "authority_configuration_sha256"}:
            raise DurableGoalError("document plan binding is malformed")
        if data["goal_sha256"] != goal.sha256:
            raise DurableGoalError("document plan goal binding differs")
        return self._plan_digest(data["plan_sha256"]), self._plan_digest(data["authority_configuration_sha256"])

    def bind_document_plan(
        self, goal: DurableGoalSpec, plan_sha256: str, authority_configuration_sha256: str
    ) -> str:
        self._plan_digest(plan_sha256)
        self._plan_digest(authority_configuration_sha256)
        if goal.followup_instruction is None:
            raise DurableGoalError("document plan requires a two-step goal")
        events = self._events(goal)
        existing = self._plan_binding(goal, events)
        if existing is not None:
            if existing != (plan_sha256, authority_configuration_sha256):
                raise DurableGoalError("document plan binding differs")
            return "already_bound"
        self._require_waiting(events)
        if self._last(events, "GOAL_EFFECT_PREPARED") is not None:
            raise DurableGoalError("document plan must precede effect preparation")
        self._append(
            goal, events, event_type="GOAL_DOCUMENT_PLAN_BOUND", phase="goal_document_bound",
            status="active", occurred_at=goal.created_at, suffix="document-plan-bound",
            data={"goal_sha256": goal.sha256, "plan_sha256": plan_sha256,
                  "authority_configuration_sha256": authority_configuration_sha256},
        )
        return "bound"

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
            for checkpoint in page:
                events = tuple(histories[checkpoint.thread_id])
                if not events or events[0].event_type != "GOAL_ADMITTED":
                    raise DurableGoalError("waiting goal admission is malformed")
                state = task_engine().goal_state(events)
                if state is None or self._thread_id(state.spec.goal_id, state.spec.owner_id) != checkpoint.thread_id:
                    raise DurableGoalError("waiting goal projection differs")
                # Failed checkpoints include both retryable and terminal work.
                if state.status == "waiting":
                    goals.append(state.spec)
        return tuple(goals)

    def record_worker_failure(
        self, goal: DurableGoalSpec, error_text: str, at: datetime
    ) -> str:
        if not error_text.strip():
            raise ValueError("durable goal worker error is empty")
        events = self._events(goal)
        self._require_waiting(events)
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
        events = self._events(goal)
        data = {
            "goal_sha256": goal.sha256,
            "wake": goal.wake.to_payload(),
        }
        if self._recorded(events, "GOAL_WAKE_SCHEDULED", data, "durable wake condition differs"):
            return "already_scheduled"
        self._require_waiting(events)
        self._append(
            goal, events,
            event_type="GOAL_WAKE_SCHEDULED",
            phase="goal_waiting",
            status="active",
            occurred_at=goal.created_at,
            suffix="wake-scheduled",
            data=data,
        )
        return "scheduled"

    def record_wake(self, goal: DurableGoalSpec, evidence: GoalEvidence) -> str:
        events = self._events(goal)
        if self._last(events, "GOAL_WAKE_SCHEDULED") is None:
            raise DurableGoalError("durable wake was not scheduled")
        self._require_waiting(events)
        payload = evidence.to_payload()
        digest = canonical_sha256(payload)
        data = {
            "condition_matched": evidence.values.get(goal.wake.field) == goal.wake.expected_value,
            "evidence": payload,
            "evidence_sha256": digest,
            "goal_sha256": goal.sha256,
        }
        existing = [
            event
            for event in events
            if event.event_type == "GOAL_EVIDENCE_READ"
            and self._data(event).get("evidence_sha256") == digest
        ]
        if existing:
            if len(existing) != 1 or self._data(existing[0]) != data:
                raise DurableGoalError("durable wake evidence differs")
            return "already_recorded"
        self._append(
            goal, events,
            event_type="GOAL_EVIDENCE_READ",
            phase="goal_evidence_read",
            status="active",
            occurred_at=evidence.observed_at,
            suffix=f"evidence-{digest[:16]}",
            data=data,
        )
        return "recorded"

    def record_pivot(self, goal: DurableGoalSpec, instruction: str) -> str:
        if instruction != goal.pivot_instruction:
            raise DurableGoalError("durable goal pivot is outside plan")
        events = self._events(goal)
        data = {
            "goal_sha256": goal.sha256,
            "selected_instruction": instruction,
        }
        if self._recorded(events, "GOAL_PLAN_PIVOTED", data, "durable goal pivot differs"):
            return "already_pivoted"
        self._require_waiting(events)
        evidence = self._required_evidence(events)
        self._append(
            goal, events,
            event_type="GOAL_PLAN_PIVOTED",
            phase="goal_pivoted",
            status="active",
            occurred_at=evidence.observed_at,
            suffix="pivoted",
            data=data,
        )
        return "pivoted"

    def prepare_effect(self, goal: DurableGoalSpec, instruction: str) -> str:
        events = self._events(goal)
        if self._last(events, "GOAL_EFFECT_COMPLETED") is not None:
            return "already_completed"
        evidence = self._required_matching_evidence(goal, events)
        selected = self._selected_instruction(goal, events)
        if instruction != selected:
            raise DurableGoalError("durable goal selected instruction differs")
        data = {
            "evidence_sha256": evidence.sha256,
            "goal_sha256": goal.sha256,
            "idempotency_key": DurableGoalWorker.effect_idempotency_key(goal),
            "selected_instruction": selected,
        }
        if self._recorded(events, "GOAL_EFFECT_PREPARED", data, "durable goal effect preparation differs"):
            return "already_prepared"
        self._require_waiting(events)
        self._append(
            goal, events,
            event_type="GOAL_EFFECT_PREPARED",
            phase="goal_effect_prepared",
            status="active",
            occurred_at=evidence.observed_at,
            suffix="effect-prepared",
            data=data,
        )
        return "prepared"

    def record_effect(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return self._record_artifact(goal, artifact, followup=False)

    def _record_artifact(self, goal: DurableGoalSpec, artifact: GoalArtifact, *, followup: bool) -> str:
        events = self._events(goal)
        step = "followup" if followup else "effect"
        completed = f"GOAL_{step.upper()}_COMPLETED"
        data = {"artifact": artifact.to_payload(), "artifact_sha256": artifact.content_sha256,
                "goal_sha256": goal.sha256}
        mismatch = "durable goal followup artifact differs" if followup else "durable goal artifact differs"
        if self._recorded(events, completed, data, mismatch):
            return "already_recorded"
        # Preserve the order of the two contracts' terminal and preparation checks.
        if followup:
            self._require_waiting(events)
        if self._last(events, f"GOAL_{step.upper()}_PREPARED") is None:
            raise DurableGoalError(f"durable goal {step} was not prepared")
        if not followup:
            self._require_waiting(events)
        self._append(
            goal, events, event_type=completed, phase=f"goal_{step}_completed",
            status="active", occurred_at=artifact.created_at, suffix=f"{step}-completed", data=data,
        )
        return "recorded"

    def prepare_followup(self, goal: DurableGoalSpec) -> str:
        events = self._events(goal)
        self._require_waiting(events)
        if goal.followup_instruction is None:
            raise DurableGoalError("durable goal has no followup")
        previous = self._required_artifact(events)
        data = {
            "goal_sha256": goal.sha256,
            "previous_artifact_sha256": canonical_sha256(previous.to_payload()),
            "selected_instruction": goal.followup_instruction,
            "idempotency_key": DurableGoalWorker.followup_idempotency_key(goal, previous),
        }
        if self._recorded(events, "GOAL_FOLLOWUP_PREPARED", data, "durable goal followup preparation differs"):
            return "already_prepared"
        self._append(
            goal, events, event_type="GOAL_FOLLOWUP_PREPARED", phase="goal_followup_prepared",
            status="active", occurred_at=previous.created_at,
            suffix="followup-prepared", data=data,
        )
        return "prepared"

    def reserve_effect_dispatch(self, goal: DurableGoalSpec, *, followup: bool) -> str:
        events = self._events(goal)
        self._require_waiting(events)
        if goal.followup_instruction is None:
            raise DurableGoalError("dispatch accounting requires a two-step goal")
        prepared_type = "GOAL_FOLLOWUP_PREPARED" if followup else "GOAL_EFFECT_PREPARED"
        completed_type = "GOAL_FOLLOWUP_COMPLETED" if followup else "GOAL_EFFECT_COMPLETED"
        prepared = self._last(events, prepared_type)
        if prepared is None or self._last(events, completed_type) is not None:
            raise DurableGoalError("durable goal dispatch is outside prepared step")
        number = 1 + sum(e.event_type == "GOAL_EFFECT_DISPATCH_RESERVED" for e in events)
        self._append(
            goal, events, event_type="GOAL_EFFECT_DISPATCH_RESERVED", phase="goal_effect_dispatch",
            status="active", occurred_at=datetime.now(tz=goal.created_at.tzinfo).replace(microsecond=0),
            suffix=f"dispatch-{number}", data={
                "goal_sha256": goal.sha256, "step": 2 if followup else 1,
                "idempotency_key": self._data(prepared)["idempotency_key"],
            },
        )
        return "reserved"

    def record_followup(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return self._record_artifact(goal, artifact, followup=True)

    def prepare_delivery(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        events = self._events(goal)
        if self._last(events, "GOAL_COMPLETED") is not None:
            return "already_completed"
        durable = self._required_artifact(events, followup=goal.followup_instruction is not None)
        if durable != artifact:
            raise DurableGoalError("durable goal delivery artifact differs")
        data = {
            "artifact_sha256": artifact.content_sha256,
            "goal_sha256": goal.sha256,
            "idempotency_key": DurableGoalWorker.delivery_idempotency_key(goal, artifact),
            "recipient": goal.delivery_recipient,
        }
        if self._recorded(events, "GOAL_DELIVERY_PREPARED", data, "durable goal delivery preparation differs"):
            return "already_prepared"
        self._require_waiting(events)
        self._append(
            goal, events,
            event_type="GOAL_DELIVERY_PREPARED",
            phase="goal_delivery_prepared",
            status="active",
            occurred_at=artifact.created_at,
            suffix="delivery-prepared",
            data=data,
        )
        return "prepared"

    def record_delivery(
        self,
        goal: DurableGoalSpec,
        artifact: GoalArtifact,
        status: str,
        reason: str | None,
    ) -> str:
        if status not in {"accepted", "rejected"}:
            raise DurableGoalError("durable goal delivery status is invalid")
        if (status == "accepted" and reason is not None) or (
            status == "rejected" and (not reason or len(reason) > 240)
        ):
            raise DurableGoalError("durable goal delivery reason is invalid")
        events = self._events(goal)
        durable = self._required_artifact(events, followup=goal.followup_instruction is not None)
        if durable != artifact or self._last(events, "GOAL_DELIVERY_PREPARED") is None:
            raise DurableGoalError("durable goal delivery was not prepared")
        terminal = self._terminal(events)
        data = {
            "artifact_sha256": artifact.content_sha256,
            "goal_sha256": goal.sha256,
            "reason": reason,
            "recipient": goal.delivery_recipient,
            "status": status,
        }
        expected_type = "GOAL_COMPLETED" if status == "accepted" else (
            "GOAL_DELIVERY_FAILED"
        )
        if terminal is not None:
            if terminal.event_type != expected_type or self._data(terminal) != data:
                raise DurableGoalError("durable goal terminal state differs")
            return "already_recorded"
        self._append(
            goal, events,
            event_type=expected_type,
            phase="goal_completed" if status == "accepted" else "goal_delivery_failed",
            status="completed" if status == "accepted" else "failed",
            occurred_at=datetime.now(tz=artifact.created_at.tzinfo).replace(microsecond=0),
            suffix="completed" if status == "accepted" else "delivery-failed",
            data=data,
        )
        return "recorded"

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
        terminal = self._terminal(events)
        data = {"goal_sha256": state.spec.sha256, "reason": reason}
        if terminal is not None:
            if terminal.event_type == "GOAL_CANCELLED" and self._data(terminal) == data:
                return "already_cancelled"
            raise DurableGoalError("terminal durable goal cannot be cancelled")
        if state.spec.followup_instruction is None and (
            self._last(events, "GOAL_EFFECT_COMPLETED") is not None
        ):
            raise DurableGoalError("completed goal effect cannot be cancelled")
        self._append(
            state.spec, events,
            event_type="GOAL_CANCELLED",
            phase="goal_cancelled",
            status="completed",
            occurred_at=at,
            suffix="cancelled",
            data=data,
        )
        return "cancelled"

    def mark_needs_help(
        self, goal: DurableGoalSpec, reason: str, at: datetime
    ) -> str:
        if not reason.strip() or len(reason) > 600:
            raise ValueError("durable goal blocker reason is invalid")
        events = self._events(goal)
        terminal = self._terminal(events)
        data = {
            "blocker_owner": f"{goal.wake.provider}:{goal.wake.resource}",
            "goal_sha256": goal.sha256,
            "reason": reason,
            "wake": goal.wake.to_payload(),
        }
        if terminal is not None:
            if terminal.event_type == "GOAL_NEEDS_HELP" and self._data(terminal) == data:
                return "already_needs_help"
            raise DurableGoalError("durable goal already reached a terminal state")
        self._append(
            goal, events,
            event_type="GOAL_NEEDS_HELP",
            phase="goal_needs_help",
            status="needs_help",
            occurred_at=at,
            suffix="needs-help",
            data=data,
        )
        return "needs_help"

    def _events(self, goal: DurableGoalSpec) -> tuple[TimelineEvent, ...]:
        events = self._timeline.events(self._thread_id(goal.goal_id, goal.owner_id))
        if not events or DurableGoalSpec.from_payload(self._data(events[0])) != goal:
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
        self._require_waiting(events)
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

    @staticmethod
    def _last(
        events: tuple[TimelineEvent, ...], event_type: str
    ) -> TimelineEvent | None:
        return next(
            (event for event in reversed(events) if event.event_type == event_type),
            None,
        )

    def _recorded(self, events, event_type, data, mismatch: str) -> bool:
        previous = self._last(events, event_type)
        if previous is None:
            return False
        if self._data(previous) != data:
            raise DurableGoalError(mismatch)
        return True

    @staticmethod
    def _terminal(events: tuple[TimelineEvent, ...]) -> TimelineEvent | None:
        return next((event for event in events if event.event_type in _TERMINAL_EVENTS), None)

    def _require_waiting(self, events: tuple[TimelineEvent, ...]) -> None:
        if self._terminal(events) is not None:
            raise DurableGoalError("terminal durable goal cannot advance")

    def _required_evidence(
        self, events: tuple[TimelineEvent, ...]
    ) -> GoalEvidence:
        event = self._last(events, "GOAL_EVIDENCE_READ")
        if event is None:
            raise DurableGoalError("durable goal evidence is missing")
        return GoalEvidence.from_payload(self._data(event).get("evidence"))

    def _required_matching_evidence(
        self, goal: DurableGoalSpec, events: tuple[TimelineEvent, ...]
    ) -> GoalEvidence:
        evidence = self._required_evidence(events)
        if evidence.values.get(goal.wake.field) != goal.wake.expected_value:
            raise DurableGoalError("durable goal wake condition is not satisfied")
        return evidence

    def _selected_instruction(
        self, goal: DurableGoalSpec, events: tuple[TimelineEvent, ...]
    ) -> str:
        pivot = self._last(events, "GOAL_PLAN_PIVOTED")
        if pivot is None:
            return goal.primary_instruction
        value = self._data(pivot).get("selected_instruction")
        if value != goal.pivot_instruction:
            raise DurableGoalError("durable goal pivot differs")
        return str(value)

    def _required_artifact(
        self, events: tuple[TimelineEvent, ...], *, followup: bool = False
    ) -> GoalArtifact:
        event = self._last(events, "GOAL_FOLLOWUP_COMPLETED" if followup
                           else "GOAL_EFFECT_COMPLETED")
        if event is None:
            raise DurableGoalError("durable goal artifact is missing")
        return GoalArtifact.from_payload(self._data(event).get("artifact"))


__all__ = ["PostgresDurableGoalStore"]
