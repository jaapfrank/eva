"""Append-only PostgreSQL repository for bounded durable goals."""

from __future__ import annotations

from dataclasses import dataclass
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


@dataclass(frozen=True, slots=True)
class _GoalJournal:
    events: tuple[TimelineEvent, ...]
    state: DurableGoalState
    latest: dict[str, TimelineEvent]
    terminal: TimelineEvent | None

    def require_waiting(self) -> None:
        if self.state.status != "waiting":
            raise DurableGoalError("terminal durable goal cannot advance")

    def artifact(self, *, first: bool = False) -> GoalArtifact:
        value = self.state.first_artifact if first else self.state.artifact
        if value is None:
            raise DurableGoalError("durable goal artifact is missing")
        return value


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
        if len(events) != 1 or events[0].event_type != "DOCUMENT_SLOT_CLAIMED":
            raise DurableGoalError("document slot journal differs")
        claim = dict(self._data(events[0]))
        expected = self._slot_thread(claim.get("slot_id"))
        if expected != thread or events[0].operation_id != claim.get("task_id"):
            raise DurableGoalError("document claim identity differs")
        return claim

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
        return self._plan_binding(goal, self._journal(goal))

    @staticmethod
    def _plan_digest(value: object) -> str:
        if not isinstance(value, str) or not is_lowercase_sha256(value):
            raise DurableGoalError("document plan digest is invalid")
        return value

    def _plan_binding(self, goal, journal: _GoalJournal):
        event = journal.latest.get("GOAL_DOCUMENT_PLAN_BOUND")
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
        journal = self._journal(goal)
        existing = self._plan_binding(goal, journal)
        if existing is not None:
            if existing != (plan_sha256, authority_configuration_sha256):
                raise DurableGoalError("document plan binding differs")
            return "already_bound"
        journal.require_waiting()
        if journal.latest.get("GOAL_EFFECT_PREPARED") is not None:
            raise DurableGoalError("document plan must precede effect preparation")
        self._append(
            journal, "GOAL_DOCUMENT_PLAN_BOUND", goal.created_at,
            {"goal_sha256": goal.sha256, "plan_sha256": plan_sha256,
             "authority_configuration_sha256": authority_configuration_sha256},
            phase="goal_document_bound", suffix="document-plan-bound",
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
        journal = self._journal(goal)
        journal.require_waiting()
        thread_id = self._thread_id(goal.goal_id, goal.owner_id)
        # Recovery checks the current checkpoint against this observed revision.
        result = self._timeline.record_recovery_failure(
            thread_id=thread_id,
            expected_revision=len(journal.events),
            checkpoint_id=f"checkpoint:{thread_id}:recovery-{len(journal.events) + 1}",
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
        journal = self._journal(goal)
        data = {
            "goal_sha256": goal.sha256,
            "wake": goal.wake.to_payload(),
        }
        if self._recorded(journal, "GOAL_WAKE_SCHEDULED", data, "durable wake condition differs"):
            return "already_scheduled"
        self._append(
            journal, "GOAL_WAKE_SCHEDULED", goal.created_at, data,
            phase="goal_waiting", suffix="wake-scheduled",
        )
        return "scheduled"

    def record_wake(self, goal: DurableGoalSpec, evidence: GoalEvidence) -> str:
        journal = self._journal(goal)
        if journal.latest.get("GOAL_WAKE_SCHEDULED") is None:
            raise DurableGoalError("durable wake was not scheduled")
        journal.require_waiting()
        digest = evidence.sha256
        prepared = journal.latest.get("GOAL_EFFECT_PREPARED")
        if prepared is not None and self._data(prepared).get("evidence_sha256") != digest:
            raise DurableGoalError("durable goal evidence changed after preparation")
        data = {
            "condition_matched": evidence.matches(goal.wake),
            "evidence": evidence.to_payload(),
            "evidence_sha256": digest,
            "goal_sha256": goal.sha256,
        }
        existing = [
            event
            for event in journal.events
            if event.event_type == "GOAL_EVIDENCE_READ"
            and self._data(event).get("evidence_sha256") == digest
        ]
        if existing:
            if len(existing) != 1 or self._data(existing[0]) != data:
                raise DurableGoalError("durable wake evidence differs")
            return "already_recorded"
        if prepared is not None:
            raise DurableGoalError("durable goal prepared evidence is missing")
        self._append(
            journal, "GOAL_EVIDENCE_READ", evidence.observed_at, data, suffix=f"evidence-{digest[:16]}",
        )
        return "recorded"

    def record_pivot(self, goal: DurableGoalSpec, instruction: str) -> str:
        if instruction != goal.pivot_instruction:
            raise DurableGoalError("durable goal pivot is outside plan")
        journal = self._journal(goal)
        data: dict[str, object] = {
            "goal_sha256": goal.sha256,
            "selected_instruction": instruction,
        }
        if self._recorded(journal, "GOAL_PLAN_PIVOTED", data, "durable goal pivot differs"):
            return "already_pivoted"
        journal.require_waiting()
        if "GOAL_EFFECT_PREPARED" in journal.latest:
            raise DurableGoalError("durable goal cannot pivot after preparation")
        evidence = journal.state.bound_evidence()
        self._append(journal, "GOAL_PLAN_PIVOTED", evidence.observed_at, data, phase="goal_pivoted")
        return "pivoted"

    def prepare_effect(
        self, goal: DurableGoalSpec, instruction: str, *, evidence_sha256: str | None = None
    ) -> str:
        journal = self._journal(goal)
        if journal.state.first_artifact is not None:
            return "already_completed"
        evidence = journal.state.bound_evidence(evidence_sha256)
        if not evidence.matches(goal.wake):
            raise DurableGoalError("durable goal wake condition is not satisfied")
        if instruction != journal.state.selected_instruction:
            raise DurableGoalError("durable goal selected instruction differs")
        data: dict[str, object] = {
            "evidence_sha256": evidence.sha256,
            "goal_sha256": goal.sha256,
            "idempotency_key": DurableGoalWorker.effect_idempotency_key(goal),
            "selected_instruction": instruction,
        }
        if self._recorded(journal, "GOAL_EFFECT_PREPARED", data, "durable goal effect preparation differs"):
            return "already_prepared"
        self._append(journal, "GOAL_EFFECT_PREPARED", evidence.observed_at, data)
        return "prepared"

    def record_effect(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return self._record_artifact(goal, artifact, followup=False)

    def _record_artifact(self, goal: DurableGoalSpec, artifact: GoalArtifact, *, followup: bool) -> str:
        journal = self._journal(goal)
        step = "followup" if followup else "effect"
        completed = f"GOAL_{step.upper()}_COMPLETED"
        data = {"artifact": artifact.to_payload(), "artifact_sha256": artifact.content_sha256,
                "goal_sha256": goal.sha256}
        mismatch = "durable goal followup artifact differs" if followup else "durable goal artifact differs"
        if self._recorded(journal, completed, data, mismatch):
            return "already_recorded"
        # Preserve the order of the two contracts' terminal and preparation checks.
        if followup:
            journal.require_waiting()
        if journal.latest.get(f"GOAL_{step.upper()}_PREPARED") is None:
            raise DurableGoalError(f"durable goal {step} was not prepared")
        self._append(journal, completed, artifact.created_at, data)
        return "recorded"

    def prepare_followup(
        self, goal: DurableGoalSpec, *, evidence_sha256: str | None = None
    ) -> str:
        journal = self._journal(goal)
        journal.require_waiting()
        if goal.followup_instruction is None:
            raise DurableGoalError("durable goal has no followup")
        previous = journal.artifact(first=True)
        evidence = journal.state.bound_evidence(evidence_sha256)
        prepared = journal.latest.get("GOAL_EFFECT_PREPARED")
        if prepared is None or self._data(prepared).get("evidence_sha256") != evidence.sha256:
            raise DurableGoalError("durable goal evidence changed after preparation")
        data: dict[str, object] = {
            "goal_sha256": goal.sha256,
            "previous_artifact_sha256": canonical_sha256(previous.to_payload()),
            "selected_instruction": goal.followup_instruction,
            "idempotency_key": DurableGoalWorker.followup_idempotency_key(goal, previous),
        }
        if self._recorded(journal, "GOAL_FOLLOWUP_PREPARED", data, "durable goal followup preparation differs"):
            return "already_prepared"
        self._append(journal, "GOAL_FOLLOWUP_PREPARED", previous.created_at, data)
        return "prepared"

    def reserve_effect_dispatch(self, goal: DurableGoalSpec, *, followup: bool) -> str:
        journal = self._journal(goal)
        journal.require_waiting()
        if goal.followup_instruction is None:
            raise DurableGoalError("dispatch accounting requires a two-step goal")
        prepared_type = "GOAL_FOLLOWUP_PREPARED" if followup else "GOAL_EFFECT_PREPARED"
        completed = journal.state.artifact if followup else journal.state.first_artifact
        prepared = journal.latest.get(prepared_type)
        if prepared is None or completed is not None:
            raise DurableGoalError("durable goal dispatch is outside prepared step")
        number = 1 + journal.state.effect_dispatch_reservations
        self._append(
            journal, "GOAL_EFFECT_DISPATCH_RESERVED",
            datetime.now(tz=goal.created_at.tzinfo).replace(microsecond=0),
            {"goal_sha256": goal.sha256, "step": 2 if followup else 1,
             "idempotency_key": self._data(prepared)["idempotency_key"]},
            phase="goal_effect_dispatch", suffix=f"dispatch-{number}",
        )
        return "reserved"

    def record_followup(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return self._record_artifact(goal, artifact, followup=True)

    @staticmethod
    def _delivery_preparation(goal: DurableGoalSpec, artifact: GoalArtifact) -> dict[str, object]:
        return {
            "artifact_sha256": artifact.content_sha256,
            "goal_sha256": goal.sha256,
            "idempotency_key": DurableGoalWorker.delivery_idempotency_key(goal, artifact),
            "recipient": goal.delivery_recipient,
        }

    def prepare_delivery(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        journal = self._journal(goal)
        if journal.state.status == "completed":
            return "already_completed"
        durable = journal.artifact()
        if durable != artifact:
            raise DurableGoalError("durable goal delivery artifact differs")
        data = self._delivery_preparation(goal, artifact)
        if self._recorded(journal, "GOAL_DELIVERY_PREPARED", data, "durable goal delivery preparation differs"):
            return "already_prepared"
        self._append(journal, "GOAL_DELIVERY_PREPARED", artifact.created_at, data)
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
        journal = self._journal(goal)
        durable = journal.artifact()
        if durable != artifact or not self._recorded(
            journal, "GOAL_DELIVERY_PREPARED", self._delivery_preparation(goal, artifact),
            "durable goal delivery preparation differs",
        ):
            raise DurableGoalError("durable goal delivery was not prepared")
        data = {
            "artifact_sha256": artifact.content_sha256,
            "goal_sha256": goal.sha256,
            "reason": reason,
            "recipient": goal.delivery_recipient,
            "status": status,
        }
        expected_type = "GOAL_COMPLETED" if status == "accepted" else "GOAL_DELIVERY_FAILED"
        if self._recorded(journal, expected_type, data, "durable goal terminal state differs", terminal=True):
            return "already_recorded"
        self._append(
            journal, expected_type, datetime.now(tz=artifact.created_at.tzinfo).replace(microsecond=0),
            data, status="completed" if status == "accepted" else "failed",
        )
        return "recorded"

    def cancel(
        self, goal_id: str, owner_id: str, reason: str, at: datetime
    ) -> str:
        if not reason.strip() or len(reason) > 240:
            raise ValueError("durable goal cancellation reason is invalid")
        journal = self._read(goal_id, owner_id)
        state = journal.state
        data: dict[str, object] = {"goal_sha256": state.spec.sha256, "reason": reason}
        if self._recorded(journal, "GOAL_CANCELLED", data,
                          "terminal durable goal cannot be cancelled", terminal=True):
            return "already_cancelled"
        if state.spec.followup_instruction is None and state.first_artifact is not None:
            raise DurableGoalError("completed goal effect cannot be cancelled")
        self._append(journal, "GOAL_CANCELLED", at, data, status="completed")
        return "cancelled"

    def mark_needs_help(
        self, goal: DurableGoalSpec, reason: str, at: datetime
    ) -> str:
        if not reason.strip() or len(reason) > 600:
            raise ValueError("durable goal blocker reason is invalid")
        journal = self._journal(goal)
        data = {
            "blocker_owner": f"{goal.wake.provider}:{goal.wake.resource}",
            "goal_sha256": goal.sha256,
            "reason": reason,
            "wake": goal.wake.to_payload(),
        }
        if self._recorded(journal, "GOAL_NEEDS_HELP", data,
                          "durable goal already reached a terminal state", terminal=True):
            return "already_needs_help"
        self._append(journal, "GOAL_NEEDS_HELP", at, data, status="needs_help")
        return "needs_help"

    def _read(self, goal_id: str, owner_id: str) -> _GoalJournal:
        events = self._timeline.events(self._thread_id(goal_id, owner_id))
        if not events:
            raise DurableGoalError("durable goal does not exist")
        journal = _GoalJournal(events, *task_engine().goal_journal(events))
        if journal.state.spec.goal_id != goal_id or journal.state.spec.owner_id != owner_id:
            raise DurableGoalError("durable goal does not match admission")
        return journal

    def _journal(self, goal: DurableGoalSpec) -> _GoalJournal:
        journal = self._read(goal.goal_id, goal.owner_id)
        if journal.state.spec != goal:
            raise DurableGoalError("durable goal does not match admission")
        return journal

    def _events(self, goal: DurableGoalSpec) -> tuple[TimelineEvent, ...]:
        """Document completion checks the original events, including duplicates."""
        return self._journal(goal).events

    def _append(
        self,
        journal: _GoalJournal,
        event_type: str,
        occurred_at: datetime,
        data: dict[str, object],
        *,
        phase: str | None = None,
        suffix: str | None = None,
        status: str = "active",
    ) -> None:
        journal.require_waiting()
        goal = journal.state.spec
        phase = phase or event_type.lower()
        suffix = suffix or phase.removeprefix("goal_").replace("_", "-")
        thread_id = self._thread_id(goal.goal_id, goal.owner_id)
        # Compare the live cursor to the exact history used by the decision.
        # Reading a newer history here could let a stale worker adopt its revision.
        state = self._timeline.load(thread_id)
        if state.revision != len(journal.events):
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

    def _recorded(
        self, journal: _GoalJournal, event_type: str, data: dict[str, object], mismatch: str,
        *, terminal: bool = False,
    ) -> bool:
        previous = journal.terminal if terminal else journal.latest.get(event_type)
        if previous is None:
            return False
        if previous.event_type != event_type or self._data(previous) != data:
            raise DurableGoalError(mismatch)
        return True


__all__ = ["PostgresDurableGoalStore"]
