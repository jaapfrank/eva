"""Receipt replay stays distinct from recovery. All inputs are synthetic."""
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.event import listen, remove

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict, OperationalTimelineError, TimelineScope,
)
from eva.application.conversation import (
    ConversationConflict, ConversationModelUsage, ConversationStopped, ConversationTurn, GroundedReply,
)
from eva.application.file_batches import BatchFilePlan, TextBatchPlan
from eva.application.repository_improvements import RepositoryCheck, RepositoryFile, RepositorySnapshot
from eva.application.task_runtime import engine
from eva.application.validated_edits import FocusedAssertionResult, FocusedValidationResult, ValidatedTextEditPlan
from tests.postgres.test_scheduled_failure_return import database


TURN = ConversationTurn.private("tenant", "installation", "owner", "dashboard:user", "new",
                                "Synthetic request", "2026-09-10T12:00:00Z", project_id="project")


@pytest.mark.parametrize("route,mode,suffix,initial,terminal", [
    ("repository_improvement", "snapshot", "snapshot",
     "REPOSITORY_SNAPSHOT_RECORDED", "REPOSITORY_IMPROVEMENT_ROLLED_BACK"),
    ("validated_file_edit", "edit_plan", "prepared",
     "VALIDATED_FILE_EDIT_PREPARED", "VALIDATED_FILE_EDIT_COMMITTED"),
    ("file_batch", "batch", "admitted", "FILE_BATCH_ADMITTED", "FILE_BATCH_COMPLETED"),
])
def test_prepared_action_rechecks_payload_and_reads_terminal_receipt(monkeypatch, route, mode, suffix, initial, terminal):
    host = PostgresConversationActions(sa.create_engine("sqlite://"))
    timeline = Mock()
    resume, receipt = Mock(), Mock()
    monkeypatch.setattr(host, "_timeline", lambda turn: timeline)
    monkeypatch.setattr(host, f"_resume_{route}", resume)
    monkeypatch.setattr(host, f"_{route}_receipt", receipt)
    plan = {
        "batch": TextBatchPlan("source", "dest", (BatchFilePlan("a", "1" * 64, "a.md", "one"),)),
        "edit_plan": ValidatedTextEditPlan("one", "checks", "old", "new", "a" * 64, "c" * 64, "d" * 64,
            FocusedValidationResult("checks", "a" * 64, True, (FocusedAssertionResult("equals", True, "b" * 64),))),
        "snapshot": RepositorySnapshot("project", "a" * 64, "b" * 64,
            (RepositoryFile("hello.txt", "old", "c" * 64),),
            (RepositoryCheck("check", "hello.txt", "contains", "new", False, "d" * 64),), datetime.now(UTC)),
    }[mode]
    native = engine()
    call = SimpleNamespace(call_id="call", name=route)
    data = native.journal_action_data(TURN, call, mode, {}, plan)
    first = SimpleNamespace(event_type=initial, payload={"data": data})
    done = (first, SimpleNamespace(event_type=terminal))
    timeline.events.side_effect = [(first,), done, done, done]
    assert native.journal_prepared(host, TURN, call, mode, {}, plan) is receipt.return_value
    admitted = timeline.create_thread.call_args.kwargs
    assert admitted["thread_id"] == "work:" + admitted["operation_id"]
    assert admitted["checkpoint_id"] == admitted["thread_id"] + ":" + suffix
    assert admitted["event_type"] == initial and admitted["phase"] == initial.lower()
    assert admitted["data"] == data
    receipt.assert_called_once_with(TURN, done)
    timeline.create_thread.side_effect = CheckpointConflict
    assert native.journal_prepared(host, TURN, call, mode, {}, plan) is receipt.return_value
    call.call_id = "changed"
    with pytest.raises(ConversationConflict):
        native.journal_prepared(host, TURN, call, mode, {}, plan)
    resume.assert_called_once_with(TURN, (first,))
    assert receipt.call_count == 2


def test_model_journal_transactions_and_stop_fence(database):
    journal = PostgresConversationJournal(database, TimelineScope.for_installation("journal-cost", "home"))
    turn = replace(TURN, project_id=None)
    journal.admit(turn)
    transactions = []

    def began(conn):
        transactions.append(1)

    listen(database, "begin", began)
    try:
        request = journal.begin_model_request(turn)
        assert len(transactions) == 2  # verified ingress and separately fenced admission
        transactions.clear()
        journal.record_model_memory_context(turn, request, style_mirror_sha256="a" * 64)
        assert len(transactions) == 2  # grouped read, then insert
        with pytest.raises(ConversationConflict, match="context differs"):
            journal.record_model_memory_context(turn, request, style_mirror_sha256="b" * 64)
        with pytest.raises(ConversationConflict, match="different ingress"):
            journal.begin_model_request(replace(turn, text="changed"))
        journal.request_turn_stop(turn)
        with pytest.raises(ConversationStopped):
            journal.begin_model_request(turn)
        usage = ConversationModelUsage.measured(model_attempts=1, tool_calls=0, input_tokens=7, output_tokens=3)
        transactions.clear()
        journal.complete_model_request(turn, request, usage)
        assert len(transactions) == 2  # already admitted usage remains writable after stop
        journal.complete_model_request(turn, request, usage)
        assert len(transactions) == 3
        assert journal.model_usage(turn) == usage
        with pytest.raises(ConversationConflict, match="admission differs"):
            journal.complete_model_request(turn, "absent", usage)
    finally:
        remove(database, "begin", began)


def test_late_reply_retention_replays_without_relaxing_strict_history(database):
    journal = PostgresConversationJournal(database, TimelineScope.for_installation("journal-order", "home"))
    turn = replace(TURN, project_id=None)
    journal.admit(turn)
    journal.commit_reply(turn, GroundedReply(conversation_id=turn.conversation_id, message_id=turn.message_id,
        text="Synthetic reply", evidence_memory_ids=(), generated_at="2026-09-10T12:00:02Z", provider="local-model"))
    completed = journal.load(turn)
    queued = journal.memory_queued(turn, completed, operation_document_id="document")
    assert journal.memory_queued(turn, completed, operation_document_id="document") == queued
    with pytest.raises(ConversationConflict, match="retention replay differs"):
        journal.memory_queued(turn, completed, operation_document_id="changed")
    with pytest.raises(ConversationConflict, match="already has a reply"):
        journal.begin_model_request(turn)
    with pytest.raises(OperationalTimelineError, match="time moved backwards"):
        journal._timeline.load_with_events(queued.thread_id)


def test_stop_after_model_snapshot_blocks_retry_and_replay_charges_once(database, monkeypatch):
    """Stop commits after the retry read but before its model-admission fence."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime

    turn = ConversationTurn.private("snapshot-stop", "home", "owner", "chat", "model:race",
                                    "Werk de opdracht uit.", "2026-09-10T12:00:00Z")
    usage = ConversationModelUsage.measured(model_attempts=1, tool_calls=0, input_tokens=7, output_tokens=3)
    snapshot, resume = Event(), Event()
    attempts = []

    class Conversation:
        def respond(self, current, recent, *, before_step, model_journal):
            request = model_journal.begin_model_request(current)
            attempts.append(request)
            model_journal.complete_model_request(current, request, usage, outcome="failed")
            timeline = model_journal._timeline
            read = timeline.load_with_events

            def pause_after_read(*args, **kwargs):
                result = read(*args, **kwargs)
                snapshot.set()
                assert resume.wait(10)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(timeline, "load_with_events", pause_after_read)
                attempts.append(model_journal.begin_model_request(current))
                pytest.fail("stopped retry obtained a second model admission")

    def runtime():
        instance = object.__new__(PostgresHindsightMemoryRuntime)
        vars(instance).update(_engine=database, _runtime_tenant_id=turn.tenant_id,
                              _runtime_installation_id=turn.installation_id, _conversation=Conversation())
        return instance

    first, duplicate = runtime(), runtime()
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(first.respond, turn)
        try:
            if not snapshot.wait(10):
                running.result(timeout=1)
                pytest.fail("retry never reached its journal read")
            with pytest.raises(ConversationConflict, match="already running"):
                duplicate.respond(turn)
            assert duplicate.request_turn_stop(turn) == turn.message_id
        finally:
            resume.set()
        stopped = running.result(timeout=10)
    assert stopped.provider == "runtime:conversation-stop" and stopped.model_usage == usage
    restarted = runtime()
    assert restarted.respond(turn) == stopped
    assert len(attempts) == 1
    assert restarted._journal(turn).model_usage(turn) == usage
