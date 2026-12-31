"""Durable bounded goals that wake, re-read evidence and close truthfully."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
from typing import Literal, Protocol

from eva.application.task_runtime import engine as task_engine
from eva.contracts.canonical_json import canonical_sha256


class DurableGoalError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class GoalWakeCondition:
    provider: str
    resource: str
    field: str
    expected_value: str
    deadline: datetime

    def __post_init__(self) -> None:
        task_engine().goal_validate("wake", self)

    def to_payload(self) -> dict[str, object]:
        return task_engine().goal_encode("wake", self)

    @classmethod
    def from_payload(cls, raw: object) -> GoalWakeCondition:
        return task_engine().goal_decode("wake", cls, raw)


@dataclass(frozen=True, slots=True)
class DurableGoalSpec:
    goal_id: str
    owner_id: str
    description: str
    primary_instruction: str
    pivot_instruction: str | None
    suitability_field: str | None
    unsuitable_value: str | None
    delivery_recipient: str
    wake: GoalWakeCondition
    created_at: datetime
    followup_instruction: str | None = None

    def __post_init__(self) -> None:
        task_engine().goal_validate("spec", self)

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.to_payload())

    def to_payload(self) -> dict[str, object]:
        return task_engine().goal_encode("spec", self)

    @classmethod
    def from_payload(cls, raw: object) -> DurableGoalSpec:
        return task_engine().goal_decode("spec", cls, raw)


@dataclass(frozen=True, slots=True)
class GoalEvidence:
    provider: str
    resource: str
    values: dict[str, str]
    observed_at: datetime
    provider_revision: str

    def __post_init__(self) -> None:
        task_engine().goal_validate("evidence", self)

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.to_payload())

    def to_payload(self) -> dict[str, object]:
        return task_engine().goal_encode("evidence", self)

    @classmethod
    def from_payload(cls, raw: object) -> GoalEvidence:
        return task_engine().goal_decode("evidence", cls, raw)


@dataclass(frozen=True, slots=True)
class GoalArtifact:
    artifact_id: str
    content: str
    media_type: str
    created_at: datetime

    def __post_init__(self) -> None:
        task_engine().goal_validate("artifact", self)

    @property
    def content_sha256(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()

    def to_payload(self) -> dict[str, object]:
        return task_engine().goal_encode("artifact", self)

    @classmethod
    def from_payload(cls, raw: object) -> GoalArtifact:
        return task_engine().goal_decode("artifact", cls, raw)


GoalStatus = Literal[
    "waiting",
    "cancelled",
    "completed",
    "delivery_failed",
    "needs_help",
]


@dataclass(frozen=True, slots=True)
class DurableGoalState:
    spec: DurableGoalSpec
    status: GoalStatus
    evidence: GoalEvidence | None = None
    selected_instruction: str | None = None
    artifact: GoalArtifact | None = None
    delivery_status: Literal["accepted", "rejected"] | None = None
    delivery_reason: str | None = None
    cancellation_reason: str | None = None
    first_artifact: GoalArtifact | None = None
    effect_dispatch_reservations: int = 0

    @property
    def completed_steps(self) -> int:
        if self.spec.followup_instruction is None:
            return int(self.artifact is not None)
        return int(self.first_artifact is not None) + int(self.artifact is not None)


class GoalEvidencePort(Protocol):
    async def read(self, condition: GoalWakeCondition) -> GoalEvidence: ...


class GoalWorkPort(Protocol):
    async def readback(
        self, *, goal: DurableGoalSpec, idempotency_key: str
    ) -> GoalArtifact | None: ...

    async def execute(
        self,
        *,
        goal: DurableGoalSpec,
        instruction: str,
        evidence: GoalEvidence,
        idempotency_key: str,
        previous_artifact: GoalArtifact | None = None,
    ) -> GoalArtifact: ...


class GoalDeliveryPort(Protocol):
    async def readback(
        self, *, recipient: str, idempotency_key: str
    ) -> tuple[Literal["accepted", "rejected"], str | None] | None: ...

    async def deliver(
        self,
        *,
        recipient: str,
        content: str,
        content_sha256: str,
        idempotency_key: str,
    ) -> tuple[Literal["accepted", "rejected"], str | None]: ...


class DurableGoalStorePort(Protocol):
    def admit(self, goal: DurableGoalSpec) -> str: ...
    def state(self, goal_id: str, owner_id: str) -> DurableGoalState | None: ...
    def schedule_wake(self, goal: DurableGoalSpec) -> str: ...
    def record_wake(self, goal: DurableGoalSpec, evidence: GoalEvidence) -> str: ...
    def record_pivot(self, goal: DurableGoalSpec, instruction: str) -> str: ...
    def prepare_effect(self, goal: DurableGoalSpec, instruction: str) -> str: ...
    def record_effect(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str: ...
    def prepare_followup(self, goal: DurableGoalSpec) -> str: ...
    def record_followup(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str: ...
    def reserve_effect_dispatch(self, goal: DurableGoalSpec, *, followup: bool) -> str: ...
    def prepare_delivery(self, goal: DurableGoalSpec, artifact: GoalArtifact) -> str: ...
    def record_delivery(
        self,
        goal: DurableGoalSpec,
        artifact: GoalArtifact,
        status: Literal["accepted", "rejected"],
        reason: str | None,
    ) -> str: ...
    def cancel(self, goal_id: str, owner_id: str, reason: str, at: datetime) -> str: ...
    def mark_needs_help(
        self, goal: DurableGoalSpec, reason: str, at: datetime
    ) -> str: ...


class DurableGoalWorker:
    def __init__(
        self,
        store: DurableGoalStorePort,
        evidence: GoalEvidencePort,
        work: GoalWorkPort,
        delivery: GoalDeliveryPort,
    ) -> None:
        self._store = store
        self._evidence = evidence
        self._work = work
        self._delivery = delivery

    async def on_wake(self, goal: DurableGoalSpec) -> DurableGoalState:
        self._store.admit(goal)
        state = self._required_state(goal)
        if state.status != "waiting":
            return state
        self._store.schedule_wake(goal)
        observe = task_engine().goal_observation
        evidence = state.evidence
        _, pivot, instruction, _ = observe(goal, evidence, evidence)
        if evidence is None or instruction is None:
            evidence = await self._evidence.read(goal.wake)
            changed, pivot, instruction, blocker = observe(goal, state.evidence, evidence)
            if changed:
                self._store.record_wake(goal, evidence)
            if instruction is None:
                if blocker is not None:
                    self._store.mark_needs_help(goal, blocker, evidence.observed_at)
                return self._required_state(goal)
        if pivot:
            self._store.record_pivot(goal, instruction)
        state = self._required_state(goal)
        if state.status != "waiting":
            return state
        followup = goal.followup_instruction
        artifact = state.first_artifact if followup is not None else state.artifact
        if artifact is None:
            result = await self._step(goal, evidence, instruction)
            if isinstance(result, DurableGoalState):
                return result
            artifact = result
        if followup is not None:
            state = self._required_state(goal)
            if state.status != "waiting":
                return state
            if state.artifact is None:
                result = await self._step(goal, evidence, followup, artifact)
                if isinstance(result, DurableGoalState):
                    return result
                artifact = result
            else:
                artifact = state.artifact
        if (state := self._required_state(goal)).status != "waiting":
            return state
        self._store.prepare_delivery(goal, artifact)
        key = self.delivery_idempotency_key(goal, artifact)
        delivered = await self._delivery.readback(
            recipient=goal.delivery_recipient, idempotency_key=key
        )
        if (state := self._required_state(goal)).status != "waiting":
            return state
        if delivered is None:
            delivered = await self._delivery.deliver(
                recipient=goal.delivery_recipient,
                content=artifact.content,
                content_sha256=artifact.content_sha256,
                idempotency_key=key,
            )
        if (state := self._required_state(goal)).status != "waiting":
            return state
        self._store.record_delivery(goal, artifact, delivered[0], delivered[1])
        return self._required_state(goal)

    async def _step(
        self, goal: DurableGoalSpec, evidence: GoalEvidence, instruction: str,
        previous: GoalArtifact | None = None,
    ) -> GoalArtifact | DurableGoalState:
        """Read back before dispatch and recheck cancellation after every await."""
        if previous is None:
            self._store.prepare_effect(goal, instruction)
            key = self.effect_idempotency_key(goal)
        else:
            self._store.prepare_followup(goal)
            key = self.followup_idempotency_key(goal, previous)
        artifact = await self._work.readback(goal=goal, idempotency_key=key)
        if (state := self._required_state(goal)).status != "waiting":
            return state
        if artifact is None:
            if goal.followup_instruction is not None:
                self._store.reserve_effect_dispatch(goal, followup=previous is not None)
            if previous is None:
                artifact = await self._work.execute(
                    goal=goal, instruction=instruction, evidence=evidence, idempotency_key=key)
            else:
                artifact = await self._work.execute(
                    goal=goal, instruction=instruction, evidence=evidence, idempotency_key=key,
                    previous_artifact=previous)
            if (state := self._required_state(goal)).status != "waiting":
                return state
        if previous is None:
            self._store.record_effect(goal, artifact)
        else:
            self._store.record_followup(goal, artifact)
        return artifact

    def _required_state(self, goal: DurableGoalSpec) -> DurableGoalState:
        state = self._store.state(goal.goal_id, goal.owner_id)
        if state is None or state.spec != goal:
            raise DurableGoalError("durable goal state differs")
        return state

    @staticmethod
    def effect_idempotency_key(goal: DurableGoalSpec) -> str:
        return task_engine().goal_key("effect", goal, None)

    @staticmethod
    def followup_idempotency_key(goal: DurableGoalSpec, artifact: GoalArtifact) -> str:
        return task_engine().goal_key("followup", goal, artifact)

    @staticmethod
    def delivery_idempotency_key(
        goal: DurableGoalSpec, artifact: GoalArtifact
    ) -> str:
        return task_engine().goal_key("delivery", goal, artifact)


__all__ = [
    "DurableGoalError",
    "DurableGoalSpec",
    "DurableGoalState",
    "DurableGoalWorker",
    "GoalArtifact",
    "GoalDeliveryPort",
    "GoalEvidence",
    "GoalEvidencePort",
    "GoalWakeCondition",
    "GoalWorkPort",
]
