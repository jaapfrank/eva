"""Replay boundaries for native decisions. No database or provider required."""
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from sqlalchemy.engine import Engine

from eva.adapters.postgres.conversation_grounding import _fragment
from eva.application.conversation import ConversationConflict, ConversationModelUsage, ConversationTurn
from eva.application.file_batches import BatchFilePlan, BatchFileResult, TextBatchPlan, TextBatchResult
from eva.application.repository_improvements import (
    RepositoryCheck, RepositoryFile, RepositoryImprovementProposal, RepositorySnapshot,
)
from eva.application.task_runtime import engine
from eva.application.validated_edits import FocusedAssertionResult, FocusedValidationResult, ValidatedTextEditPlan
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256


def event(kind, **data):
    return SimpleNamespace(event_type=kind, payload={"data": data})


@pytest.fixture
def turn():
    return ConversationTurn.private("tenant", "installation", "owner", "dashboard:user", "new",
                                    "Lees opnieuw het weer", "2026-09-10T12:00:00Z")


def test_unknown_request_survives_unordered_usage_replay():
    usage = ConversationModelUsage.measured(model_attempts=2, tool_calls=1, input_tokens=47, output_tokens=7)
    def row(request, recorded=False):
        if recorded:
            return SimpleNamespace(event_type="CONVERSATION_MODEL_RECORDED",
                                   data={"request_id": request, "usage": usage.to_wire()})
        return SimpleNamespace(event_type="CONVERSATION_MODEL_ADMITTED", data={"request_id": request})

    native = engine()
    assert native.conversation_usage([]) == ConversationModelUsage.unmeasured()
    rows = [row("first", True), row("unknown"), row("first")]
    assert native.conversation_usage(rows) == ConversationModelUsage.partial(
        model_attempts=3, tool_calls=1, input_tokens=47, output_tokens=7)
    with pytest.raises(ConversationConflict, match="duplicate events"):
        native.conversation_usage(rows + rows)
    with pytest.raises(ConversationConflict, match="no admission"):
        native.conversation_usage(rows[:1])


def test_recovered_repository_choice_revalidates_exact_failed_check(turn):
    native = engine()
    check = RepositoryCheck("check", "hello.txt", "contains", "new", False, "d" * 64)
    snapshot = RepositorySnapshot("project", "a" * 64, "b" * 64,
        (RepositoryFile("hello.txt", "old", "c" * 64),), (check,), datetime.now(UTC))
    proposal = RepositoryImprovementProposal("check", "outdated", "incorrect content", "hello.txt", "old", "new")
    for kind, value in (("snapshot", snapshot), ("proposal", proposal)):
        assert native.conversation_record(kind, native.conversation_record(kind, value, False), True) == value
    prepared = {"source_message_id": turn.message_id, "repository_sha256": snapshot.repository_sha256,
                "problem_evidence_sha256": check.evidence_sha256}
    assert native.conversation_choice(snapshot, proposal, prepared, turn) == check
    with pytest.raises(ConversationConflict, match="ungrounded"):
        native.conversation_choice(snapshot, replace(proposal, target_path="other.txt"), prepared, turn)
    for key in prepared:
        with pytest.raises(ConversationConflict, match="snapshot binding"):
            native.conversation_choice(snapshot, proposal, {**prepared, key: "changed"}, turn)


def test_edit_sha_and_multibyte_limits_are_distinct(turn):
    native = engine()
    args = {"target_path": "one", "test_manifest_path": "checks", "old_text": "old", "new_text": "é" * 4096}
    assert native.conversation_arguments("edit", args) == args
    with pytest.raises(ConversationConflict, match="value is invalid"):
        native.conversation_arguments("edit", {**args, "new_text": args["new_text"] + "x"})
    baseline = FocusedValidationResult("checks", "a" * 64, True, (FocusedAssertionResult("equals", True, "b" * 64),))
    plan = ValidatedTextEditPlan("one", "checks", "old", "new", "a" * 64, "c" * 64, "d" * 64, baseline)
    data = native.conversation_record("edit_plan", plan, False)
    first = event("VALIDATED_FILE_EDIT_PREPARED", conversation_id=turn.conversation_id,
                  principal_id=turn.principal_id, source_message_id=turn.message_id, **data)
    assert native.conversation_plan("edit", turn, first) == plan
    first.payload["data"]["proposed_content"] = "other"
    with pytest.raises(ConversationConflict, match="plan hashes differ"):
        native.conversation_plan("edit", turn, first)


def test_batch_terminal_state_follows_persisted_evidence(turn):
    native = engine()
    plan = TextBatchPlan("source", "dest", (BatchFilePlan("a", "1" * 64, "a.md", "one"),
                                              BatchFilePlan("b", "2" * 64, "b.md", "two")))
    data = native.conversation_record("batch", plan, False)
    first = event("FILE_BATCH_ADMITTED", source_message_id=turn.message_id, action_call_id="batch",
                  conversation_id=turn.conversation_id, principal_id=turn.principal_id, **data)
    assert native.conversation_plan("batch", turn, first) == plan
    result = TextBatchResult((BatchFileResult("a", "a.md", "written", "3" * 64),
                              BatchFileResult("b", "b.md", "failed", error_code="destination_unavailable")))
    attempt = native.conversation_batch("attempt", result)
    assert native.conversation_batch("retry", attempt) is True
    attempt["failures"][0]["retryable"] = 1
    assert native.conversation_batch("retry", attempt) is False
    last = event(native.conversation_batch("finish", attempt), source_message_id=turn.message_id,
                 attempt_count=1, **attempt)
    events = (first, event("FILE_BATCH_ATTEMPT_RECORDED", **attempt), last)
    assert native.conversation_receipt("batch", turn, events).output["status"] == "partial"
    last.event_type = "FILE_BATCH_COMPLETED"
    with pytest.raises(ConversationConflict, match="bestandsbatchevents"):
        native.conversation_receipt("batch", turn, events)


def test_bounded_fragment_hash_covers_even_omitted_characters():
    data: dict[str, JsonValue] = {"é": "📻", "a": "test"}
    assert _fragment(data, 7) == {"text": '{"a":"t', "source_characters": len('{"a":"test","é":"📻"}'),
                                  "truncated": True, "sha256": canonical_sha256(data)}



def test_repeated_request_selects_only_unique_latest_authorized_schema(turn):
    native = engine()
    first = {"occurred_at": 2, "payload": {"data": {"text": turn.text}}}
    second = {"occurred_at": 1, "payload": {"data": {"text": turn.text}}}
    admitted = {"occurred_at": 3, "payload": {"data": {"action_name": "read_forecast", "source_message_id": "first"}}}
    sources = {"first": first, "second": second}
    assert native.conversation_repeat(turn, sources, [admitted]) is admitted
    second["occurred_at"] = 2
    assert native.conversation_repeat(turn, sources, [admitted]) is None
    second["occurred_at"] = 1
    assert native.conversation_repeat(turn, sources, [admitted, admitted.copy()]) is None


def test_replay_needs_same_initial_event_and_payload(turn):
    from eva.adapters.postgres.conversation_actions import PostgresConversationActions
    from eva.adapters.postgres.operational_timeline import CheckpointConflict, PostgresOperationalTimeline

    original = event("FILE_BATCH_ADMITTED", action_call_id="one")
    actions = PostgresConversationActions(create_autospec(Engine, instance=True))
    timeline = create_autospec(PostgresOperationalTimeline, instance=True)
    timeline.create_thread.side_effect = CheckpointConflict
    timeline.events.return_value = (original,)

    def replay(call_id):
        return actions._admit_action(timeline, turn, "thread", {"action_call_id": call_id},
            checkpoint="admitted", event_type="FILE_BATCH_ADMITTED", phase="file_batch_admitted",
            operation_id="batch", conflict="replay differs")

    assert replay("one") == (original,)
    with pytest.raises(ConversationConflict, match="replay differs"):
        replay("two")
    original.event_type = "FILE_BATCH_COMPLETED"
    with pytest.raises(ConversationConflict, match="replay differs"):
        replay("one")
