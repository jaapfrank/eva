from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from eva.adapters.postgres.durable_goals import PostgresDurableGoalStore
from eva.adapters.postgres.operational_timeline import CheckpointConflict, OperationalTimelineError
from eva.application.durable_goals import (
    DurableGoalError,
    DurableGoalSpec,
    DurableGoalWorker,
    GoalArtifact,
    GoalEvidence,
    GoalWakeCondition,
)
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256


NOW = datetime(2026, 8, 24, 7, 0, tzinfo=UTC)


class Timeline:
    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []
        self.thread_id = ""

    def create_thread(self, **values):  # type: ignore[no-untyped-def]
        self.thread_id = values["thread_id"]
        self.rows.append(
            SimpleNamespace(
                event_type=values["event_type"], payload={"data": values["data"]}
            )
        )

    def events(self, _thread_id: str):  # type: ignore[no-untyped-def]
        return tuple(self.rows)

    def load(self, _thread_id: str):  # type: ignore[no-untyped-def]
        return SimpleNamespace(revision=len(self.rows))

    def transition(self, **values):  # type: ignore[no-untyped-def]
        assert values["expected_revision"] == len(self.rows)
        self.rows.append(
            SimpleNamespace(
                event_type=values["event_type"], payload={"data": values["data"]}
            )
        )

    def list_checkpoints(self, **_values):  # type: ignore[no-untyped-def]
        return (SimpleNamespace(thread_id=self.thread_id),)

    def grouped_events(self, states):
        return {state.thread_id: self.rows for state in states}


def spec(goal_id: str = "goal-1") -> DurableGoalSpec:
    return DurableGoalSpec(
        goal_id=goal_id,
        owner_id="jaap",
        description="Wacht op vrijgave en maak één resultaat",
        primary_instruction="Maak primair",
        pivot_instruction="Maak alternatief",
        suitability_field="route",
        unsuitable_value="blocked",
        delivery_recipient="sink-a",
        wake=GoalWakeCondition(
            "goal-test",
            "release-1",
            "ready",
            "yes",
            NOW + timedelta(hours=1),
        ),
        created_at=NOW,
    )


def store_with_timeline() -> tuple[PostgresDurableGoalStore, Timeline]:
    timeline = Timeline()
    store = object.__new__(PostgresDurableGoalStore)
    store._timeline = timeline  # type: ignore[attr-defined]
    return store, timeline


def test_store_persists_wake_pivot_effect_and_delivery_separately() -> None:
    store, timeline = store_with_timeline()
    goal = spec()
    evidence = GoalEvidence(
        "goal-test",
        "release-1",
        {"ready": "yes", "route": "blocked"},
        NOW + timedelta(minutes=1),
        "2",
    )
    artifact = GoalArtifact(
        "artifact-1", "Een inhoudelijk resultaat", "text/plain", NOW + timedelta(minutes=2)
    )

    assert store.admit(goal) == "admitted"
    assert store.schedule_wake(goal) == "scheduled"
    assert store.schedule_wake(goal) == "already_scheduled"
    assert store.record_wake(goal, evidence) == "recorded"
    assert store.record_wake(goal, evidence) == "already_recorded"
    assert store.record_pivot(goal, "Maak alternatief") == "pivoted"
    assert store.prepare_effect(goal, "Maak alternatief") == "prepared"
    assert store.record_effect(goal, artifact) == "recorded"
    assert store.prepare_delivery(goal, artifact) == "prepared"
    assert store.record_delivery(goal, artifact, "accepted", None) == "recorded"

    state = store.state(goal.goal_id, goal.owner_id)
    assert state is not None
    assert state.status == "completed"
    assert state.selected_instruction == "Maak alternatief"
    assert state.artifact == artifact
    assert [row.event_type for row in timeline.rows] == [
        "GOAL_ADMITTED",
        "GOAL_WAKE_SCHEDULED",
        "GOAL_EVIDENCE_READ",
        "GOAL_PLAN_PIVOTED",
        "GOAL_EFFECT_PREPARED",
        "GOAL_EFFECT_COMPLETED",
        "GOAL_DELIVERY_PREPARED",
        "GOAL_COMPLETED",
    ]


def test_cancelled_goal_cannot_later_execute() -> None:
    store, timeline = store_with_timeline()
    goal = spec("goal-cancel")
    store.admit(goal)
    store.schedule_wake(goal)

    assert store.cancel(goal.goal_id, goal.owner_id, "Niet meer nodig", NOW) == (
        "cancelled"
    )
    assert store.cancel(goal.goal_id, goal.owner_id, "Niet meer nodig", NOW) == (
        "already_cancelled"
    )
    with pytest.raises(DurableGoalError, match="terminal"):
        store.record_wake(
            goal,
            GoalEvidence(
                "goal-test", "release-1", {"ready": "yes"}, NOW, "3"
            ),
        )
    assert [row.event_type for row in timeline.rows] == [
        "GOAL_ADMITTED",
        "GOAL_WAKE_SCHEDULED",
        "GOAL_CANCELLED",
    ]


def test_rejected_delivery_is_terminally_distinct_from_cancelled() -> None:
    store, _ = store_with_timeline()
    goal = spec("goal-rejected")
    evidence = GoalEvidence(
        "goal-test", "release-1", {"ready": "yes"}, NOW, "1"
    )
    artifact = GoalArtifact("artifact-2", "Resultaat", "text/plain", NOW)
    store.admit(goal)
    store.schedule_wake(goal)
    store.record_wake(goal, evidence)
    store.prepare_effect(goal, goal.primary_instruction)
    store.record_effect(goal, artifact)
    store.prepare_delivery(goal, artifact)
    store.record_delivery(goal, artifact, "rejected", "recipient_rejected")

    state = store.state(goal.goal_id, goal.owner_id)
    assert state is not None
    assert state.status == "delivery_failed"
    assert state.delivery_status == "rejected"
    assert state.cancellation_reason is None

    assert store.waiting(observed_before=NOW + timedelta(minutes=1)) == ()


def test_projection_prioritizes_cancellation_and_counts_dispatches() -> None:
    store, timeline = store_with_timeline()
    goal = spec()
    assert store.state(goal.goal_id, goal.owner_id) is None
    store.admit(goal)
    for kind in ("GOAL_EFFECT_DISPATCH_RESERVED", "GOAL_EFFECT_DISPATCH_RESERVED",
                 "GOAL_COMPLETED", "GOAL_NEEDS_HELP", "GOAL_CANCELLED"):
        data = ({"reason": "cancel", "goal_sha256": goal.sha256}
                if kind == "GOAL_CANCELLED" else {"status": "accepted"})
        timeline.rows.append(SimpleNamespace(event_type=kind, payload={"data": data}))
    state = store.state(goal.goal_id, goal.owner_id)
    assert state is not None and state.status == "cancelled"
    assert state.cancellation_reason == "cancel" and state.delivery_status is None
    assert state.effect_dispatch_reservations == 2
    assert store.cancel(goal.goal_id, goal.owner_id, "cancel", NOW) == "already_cancelled"
    with pytest.raises(DurableGoalError, match="terminal"):
        store.mark_needs_help(goal, "not cancelled", NOW)


@pytest.mark.parametrize("kind", ["GOAL_COMPLETED", "GOAL_PLAN_PIVOTED", "GOAL_DELIVERY_FAILED"])
def test_projection_rejects_malformed_result(kind: str) -> None:
    store, timeline = store_with_timeline()
    goal = spec()
    store.admit(goal)
    timeline.rows.append(SimpleNamespace(event_type=kind, payload={"data": {}}))
    with pytest.raises(DurableGoalError):
        store.state(goal.goal_id, goal.owner_id)


@pytest.mark.parametrize(("kind", "status", "reason"), [
    ("GOAL_COMPLETED", "rejected", "delivery result is malformed"),
    ("GOAL_DELIVERY_FAILED", "accepted", "delivery result is malformed"),
    ("GOAL_COMPLETED", "accepted", "artifact is missing"),
])
def test_read_and_write_reject_the_same_inconsistent_receipt(kind, status, reason):
    store, timeline = store_with_timeline()
    goal = spec()
    store.admit(goal)
    timeline.rows.append(SimpleNamespace(event_type=kind, payload={"data": {"status": status}}))
    with pytest.raises(DurableGoalError, match=reason):
        store.state(goal.goal_id, goal.owner_id)
    with pytest.raises(DurableGoalError, match=reason):
        store.schedule_wake(goal)
    assert len(timeline.rows) == 2


@pytest.mark.parametrize(("row", "field"), [
    (-1, "artifact_sha256"), (-1, "goal_sha256"), (-1, "recipient"), (-1, "reason"),
    (-2, "artifact_sha256"), (-2, "goal_sha256"), (-2, "recipient"), (-2, "idempotency_key"),
    (-1, "status_only"), (-2, "missing_preparation"),
])
def test_completed_receipt_must_match_preparation_owner_and_result(row, field):
    store, timeline = store_with_timeline()
    goal = spec()
    artifact = GoalArtifact("final", "Resultaat", "text/plain", NOW)
    store.admit(goal)
    store.schedule_wake(goal)
    store.record_wake(goal, GoalEvidence("goal-test", "release-1", {"ready": "yes"}, NOW, "1"))
    store.prepare_effect(goal, goal.primary_instruction)
    store.record_effect(goal, artifact)
    store.prepare_delivery(goal, artifact)
    store.record_delivery(goal, artifact, "accepted", None)
    if field == "missing_preparation":
        del timeline.rows[row]
    elif field == "status_only":
        timeline.rows[row].payload["data"] = {"status": "accepted"}
    else:
        timeline.rows[row].payload["data"][field] = "different"
    with pytest.raises(DurableGoalError, match="delivery"):
        store.state(goal.goal_id, goal.owner_id)
    with pytest.raises(DurableGoalError, match="delivery"):
        store.schedule_wake(goal)


@pytest.mark.parametrize("when", ["before_preparation", "during_readback"])
def test_worker_rechecks_exact_evidence_without_dispatching_when_observation_changes(when):
    store, timeline = store_with_timeline()
    goal = spec()
    original = GoalEvidence("goal-test", "release-1", {"ready": "yes"}, NOW, "1")
    changed = replace(original, provider_revision="2")
    store.admit(goal)
    store.schedule_wake(goal)
    store.record_wake(goal, original)
    evidence, work, delivery = AsyncMock(), AsyncMock(), AsyncMock()
    prepare = store.prepare_effect

    def before_prepare(*args, **kwargs):
        if when == "before_preparation":
            store.record_wake(goal, changed)
        return prepare(*args, **kwargs)

    async def readback(**kwargs):
        assert store.record_wake(goal, original) == "already_recorded"
        with pytest.raises(DurableGoalError, match="evidence changed"):
            store.record_wake(goal, changed)
        # Simulate another writer still running an earlier release.
        timeline.rows.append(SimpleNamespace(event_type="GOAL_EVIDENCE_READ", payload={"data": {
            "condition_matched": True, "evidence": changed.to_payload(),
            "evidence_sha256": changed.sha256, "goal_sha256": goal.sha256,
        }}))
        return None

    work.readback.side_effect = readback
    with (patch.object(timeline, "create_thread", side_effect=CheckpointConflict),
          patch.object(store, "prepare_effect", side_effect=before_prepare),
          pytest.raises(DurableGoalError, match="evidence changed")):
        asyncio.run(DurableGoalWorker(store, evidence, work, delivery).on_wake(goal))
    assert work.readback.await_count == int(when == "during_readback")
    work.execute.assert_not_awaited()
    delivery.deliver.assert_not_awaited()


def test_two_step_journal_preserves_preparations_and_accepts_only_the_final_result():
    store, timeline = store_with_timeline()
    goal = replace(spec(), followup_instruction="Controleer het resultaat")
    first = GoalArtifact("first", "Concept", "text/plain", NOW)
    final = GoalArtifact("final", "Gecontroleerd", "text/plain", NOW)
    evidence = GoalEvidence("goal-test", "release-1", {"ready": "yes"}, NOW, "1")
    store.admit(goal)
    with patch.object(timeline, "transition", wraps=timeline.transition) as writes:
        store.bind_document_plan(goal, "a" * 64, "b" * 64)
        store.schedule_wake(goal)
        with pytest.raises(DurableGoalError, match="crossed its wake scope"):
            store.record_wake(goal, replace(evidence, resource="release-2"))
        store.record_wake(goal, evidence)
        store.prepare_effect(goal, goal.primary_instruction)
        store.reserve_effect_dispatch(goal, followup=False)
        store.record_effect(goal, first)
        assert store.prepare_effect(goal, goal.primary_instruction) == "already_completed"
        with pytest.raises(DurableGoalError, match="outside prepared step"):
            store.reserve_effect_dispatch(goal, followup=False)
        with pytest.raises(DurableGoalError, match="evidence changed"):
            store.prepare_followup(goal, evidence_sha256=replace(evidence, provider_revision="2").sha256)
        store.prepare_followup(goal)
        store.reserve_effect_dispatch(goal, followup=True)
        store.record_followup(goal, final)
        with pytest.raises(DurableGoalError, match="delivery artifact differs"):
            store.prepare_delivery(goal, first)
        store.prepare_delivery(goal, final)
        state = store.state(goal.goal_id, goal.owner_id)
        assert state is not None and state.status == "waiting" and state.completed_steps == 2
        assert state.effect_dispatch_reservations == 2
        assert state.first_artifact == first and state.artifact == final
        assert store.record_delivery(goal, final, "accepted", None) == "recorded"
        assert store.record_delivery(goal, final, "accepted", None) == "already_recorded"
        with pytest.raises(DurableGoalError, match="terminal state differs"):
            store.record_delivery(goal, final, "rejected", "conflict")
    assert [call.kwargs["checkpoint_id"].split(":")[-1] for call in writes.call_args_list] == [
        "document-plan-bound", "wake-scheduled", f"evidence-{evidence.sha256[:16]}",
        "effect-prepared", "dispatch-1", "effect-completed", "followup-prepared",
        "dispatch-2", "followup-completed", "delivery-prepared", "completed",
    ]
    assert [call.kwargs["status"] for call in writes.call_args_list] == ["active"] * 10 + ["completed"]


def test_restart_recovers_only_the_missing_followup_receipt_before_one_delivery():
    store, timeline = store_with_timeline()
    goal = replace(spec(), followup_instruction="Controleer het resultaat")
    first = GoalArtifact("first", "Concept", "text/plain", NOW)
    final = GoalArtifact("final", "Gecontroleerd", "text/plain", NOW)
    store.admit(goal)
    store.schedule_wake(goal)
    store.record_wake(goal, GoalEvidence("goal-test", "release-1", {"ready": "yes"}, NOW, "1"))
    store.prepare_effect(goal, goal.primary_instruction)
    store.record_effect(goal, first)
    store.prepare_followup(goal)
    store.reserve_effect_dispatch(goal, followup=True)

    evidence, work, delivery = AsyncMock(), AsyncMock(), AsyncMock()
    work.readback.return_value = final
    delivery.readback.return_value = None
    delivery.deliver.return_value = ("accepted", None)
    worker = DurableGoalWorker(store, evidence, work, delivery)
    with patch.object(timeline, "create_thread", side_effect=CheckpointConflict):
        state = asyncio.run(worker.on_wake(goal))
        assert asyncio.run(worker.on_wake(goal)) == state
    assert state.status == "completed" and state.artifact == final
    assert state.effect_dispatch_reservations == 1
    evidence.read.assert_not_awaited()
    work.readback.assert_awaited_once_with(
        goal=goal, idempotency_key=worker.followup_idempotency_key(goal, first),
    )
    work.execute.assert_not_awaited()
    delivery.deliver.assert_awaited_once_with(
        recipient=goal.delivery_recipient, content=final.content, content_sha256=final.content_sha256,
        idempotency_key=worker.delivery_idempotency_key(goal, final),
    )


def test_waiting_batches_verified_sources_in_order_and_rejects_cross_owner_history():
    store, timeline = store_with_timeline()
    goals = [spec(f"work-{i}") for i in range(35)]
    keys = [store._thread_id(goal.goal_id, goal.owner_id) for goal in goals]
    states = [SimpleNamespace(thread_id=key) for key in keys]
    histories = {key: [SimpleNamespace(event_type="GOAL_ADMITTED", payload={"data": goal.to_payload()})]
                 for key, goal in zip(keys, goals)}
    histories[keys[4]].append(SimpleNamespace(event_type="GOAL_DELIVERY_FAILED",
                                               payload={"data": {"status": "rejected"}}))
    with (patch.object(timeline, "list_checkpoints", return_value=states),
          patch.object(timeline, "events", side_effect=AssertionError("individual history read")),
          patch.object(timeline, "grouped_events", return_value=histories) as batches):
        found = store.waiting(observed_before=NOW, limit=len(states))
        assert found == tuple(goal for goal in reversed(goals) if goal != goals[4])
        assert [len(call.args[0]) for call in batches.call_args_list] == [32, 3]
        histories[keys[0]][0].payload["data"]["owner_id"] = "someone-else"
        with pytest.raises(DurableGoalError, match="projection differs"):
            store.waiting(observed_before=NOW, limit=len(states))


def test_append_cannot_adopt_a_new_revision_after_making_its_decision():
    store, timeline = store_with_timeline()
    goal = spec()
    store.admit(goal)
    original_load = timeline.load

    def concurrent_read(thread):
        timeline.rows.append(SimpleNamespace(event_type="RECOVERY_FAILED", payload={"data": {}}))
        return original_load(thread)

    with (patch.object(timeline, "load", side_effect=concurrent_read),
          patch.object(timeline, "events", wraps=timeline.events) as reads):
        with pytest.raises(DurableGoalError, match="raced another worker"):
            store.schedule_wake(goal)
        reads.assert_called_once()
    assert [row.event_type for row in timeline.rows] == ["GOAL_ADMITTED", "RECOVERY_FAILED"]


def test_document_page_keeps_hash_identity_and_single_record_checks_in_one_batch():
    engine = MagicMock()
    engine.url.get_backend_name.return_value = "postgresql"
    connection = engine.begin.return_value.__enter__.return_value
    store = PostgresDurableGoalStore(engine, tenant_id="test", installation_id="fixture")
    rows = []
    for slot in ("slot-a", "slot-b"):
        payload: dict[str, JsonValue] = {"data": {"slot_id": slot, "task_id": "job-" + slot}}
        rows.append(SimpleNamespace(
            thread_id=store._slot_thread(slot), operation_id="job-" + slot,
            event_id=uuid4(), checkpoint_id="checkpoint-" + slot, sequence=1,
            event_type="DOCUMENT_SLOT_CLAIMED", occurred_at=NOW, payload=payload,
            payload_sha256=bytes.fromhex(canonical_sha256(payload))))
    page = SimpleNamespace(all=lambda: rows)
    # First execute applies the installation scope. The next two select keys and events.
    connection.execute.side_effect = [None, page, list(reversed(rows))]
    assert store.document_claims() == tuple((r.thread_id, r.payload["data"]) for r in rows)
    assert connection.execute.call_count == 3 and engine.begin.call_count == 1
    connection.execute.side_effect = [None, page, rows + rows[:1]]
    with pytest.raises(DurableGoalError, match="journal differs"):
        store.document_claims()
    rows[0].operation_id = "other"
    connection.execute.side_effect = [None, page, rows]
    with pytest.raises(DurableGoalError, match="identity differs"):
        store.document_claims()
    rows[0].payload_sha256 = bytes(32)
    connection.execute.side_effect = [None, page, rows]
    with pytest.raises(OperationalTimelineError, match="hash differs"):
        store.document_claims()
