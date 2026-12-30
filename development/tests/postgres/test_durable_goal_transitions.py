"""Replay and ordering checks for durable goals, using the real store over its in-memory timeline."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from typing import cast

import pytest

from eva.application.durable_goals import DurableGoalError, DurableGoalWorker, GoalArtifact, GoalEvidence
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from tests.postgres.test_durable_goal_store import NOW, spec, store_with_timeline


def test_two_step_dispatch_and_delivery_bind_the_original_artifact():
    store, timeline = store_with_timeline()
    goal = replace(spec(), followup_instruction="Controleer de uitkomst")
    proof = GoalEvidence("goal-test", "release-1", {"ready": "yes"}, NOW, "1")
    first = GoalArtifact("source", "Uitkomst", "text/plain", NOW)
    final = GoalArtifact("checked", "Gecontroleerd", "text/plain", NOW)
    store.admit(goal)
    assert store.bind_document_plan(goal, "1" * 64, "a" * 64) == "bound"
    assert store.bind_document_plan(goal, "1" * 64, "a" * 64) == "already_bound"
    with pytest.raises(DurableGoalError, match="binding differs"):
        store.bind_document_plan(goal, "1" * 64, "b" * 64)
    store.schedule_wake(goal)
    store.record_wake(goal, proof)
    store.prepare_effect(goal, goal.primary_instruction)
    store.reserve_effect_dispatch(goal, followup=False)
    assert timeline.rows[-1].payload["data"]["idempotency_key"] == DurableGoalWorker.effect_idempotency_key(goal)
    store.record_effect(goal, first)
    with pytest.raises(DurableGoalError, match="outside prepared step"):
        store.reserve_effect_dispatch(goal, followup=False)
    store.prepare_followup(goal)
    store.reserve_effect_dispatch(goal, followup=True)
    data = timeline.rows[-1].payload["data"]
    assert data["step"] == 2
    assert data["idempotency_key"] == "goal-followup:" + canonical_sha256({
        "goal_sha256": goal.sha256, "previous_artifact_sha256": canonical_sha256(cast(JsonValue, first.to_payload())),
    })
    store.record_followup(goal, final)
    with pytest.raises(DurableGoalError, match="artifact differs"):
        store.prepare_delivery(goal, first)
    store.prepare_delivery(goal, final)
    assert store.record_delivery(goal, final, "accepted", None) == "recorded"
    count = len(timeline.rows)
    assert store.record_delivery(goal, final, "accepted", None) == "already_recorded"
    with pytest.raises(DurableGoalError, match="terminal state differs"):
        store.record_delivery(goal, final, "rejected", "later")
    state = store.state(goal.goal_id, goal.owner_id)
    assert state and state.completed_steps == 2 and state.effect_dispatch_reservations == 2
    assert len(timeline.rows) == count


def test_cross_scope_evidence_and_repeated_input_never_advance_the_journal():
    store, timeline = store_with_timeline()
    goal = spec()
    store.admit(goal)
    store.schedule_wake(goal)
    proof = GoalEvidence("goal-test", "release-1", {"ready": "no"}, NOW, "1")
    for forged in (replace(proof, resource="other"), replace(proof, provider="other")):
        with pytest.raises(DurableGoalError, match="scope"):
            store.record_wake(goal, forged)
    assert store.record_wake(goal, proof) == "recorded"
    assert store.record_wake(goal, proof) == "already_recorded"
    with pytest.raises(DurableGoalError, match="not satisfied"):
        store.prepare_effect(goal, goal.primary_instruction)
    assert len(timeline.rows) == 3


def test_utf8_byte_limit_whole_seconds_and_payload_tampering():
    content = "é" * 32768
    artifact = GoalArtifact("result", content, "text/markdown", NOW)
    assert artifact.content_sha256 == sha256(content.encode()).hexdigest()
    assert GoalArtifact.from_payload(artifact.to_payload()) == artifact
    with pytest.raises(ValueError, match="content"):
        replace(artifact, content=content + "x")
    with pytest.raises(ValueError, match="whole seconds"):
        replace(artifact, created_at=NOW + timedelta(microseconds=1))
    with pytest.raises(DurableGoalError, match="shape or hash"):
        GoalArtifact.from_payload({**artifact.to_payload(), "content_sha256": "0" * 64})
