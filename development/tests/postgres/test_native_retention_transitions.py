"""Outbox policy checks use synthetic documents and a disposable race fixture."""
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sql_event

from eva.adapters.postgres.operational_timeline import CheckpointConflict
from eva.application.memory import MemoryRetentionReceipt
from eva.application.task_runtime import engine
from tests.postgres.test_memory_rules import DOC, HASH, THREAD, event


def test_attempts_preserve_retry_evidence_and_never_schedule_a_fourth_attempt():
    runtime = engine()
    state = SimpleNamespace(thread_id=THREAD, status="failed", retry_count=2, last_error_fingerprint=HASH)
    assert runtime.retention_attempt(state, DOC) == {
        "checkpoint_id": THREAD + ":attempt:3", "retry_count": 3,
        "last_error_fingerprint": HASH, "phase": "memory_retaining",
        "event_type": "MEMORY_RETAIN_ATTEMPTED", "status": "waiting_for_proof",
        "data": {"attempt": 3, "document_id": DOC.document_id},
    }
    failed = runtime.retention_failure(state, DOC, "a" * 64)
    assert failed["retry_count"] == 2 and failed["checkpoint_id"] == THREAD + ":retry:2"
    assert failed["data"] == {
        "document_id": DOC.document_id, "error_fingerprint": "a" * 64, "retry_count": 2,
    }
    state.retry_count = 3
    restart = runtime.retention_attempt(state, DOC)
    terminal = runtime.retention_failure(state, DOC, "b" * 64)
    for plan in (restart, terminal):
        assert plan["checkpoint_id"] == THREAD + ":needs-help" and plan["retry_count"] == 3
        assert plan["status"] == "needs_help" and plan["event_type"] == "MEMORY_RETAIN_NEEDS_HELP"
    assert restart["data"]["reason"] == "retry_budget_exhausted_after_ambiguous_restart"
    assert restart["last_error_fingerprint"] == HASH
    assert terminal["last_error_fingerprint"] == "b" * 64
    for status in ("completed", "needs_help"):
        state.status = status
        assert runtime.retention_attempt(state, DOC) is None


def test_redaction_is_immutable_and_only_an_exact_proof_is_replayable():
    runtime = engine()
    source = runtime.retention_data(DOC)
    owner = sha256(DOC.principal_id.encode()).hexdigest()
    args = (owner, DOC.document_id, HASH, "2026-03-08T11:00:02Z")
    digest, redacted = runtime.retention_redaction(source, *args)
    assert source["content"] == DOC.content and "content_erasure" not in source
    assert "content" not in redacted and digest == sha256(DOC.source_ref.encode()).hexdigest()
    assert redacted["content_erasure"] == {
        "contract": "EvaConversationContentErasure/v1", "erased_at": args[-1],
        "message_sha256": digest, "operation_sha256": HASH, "principal_sha256": owner, "status": "erased",
    }
    assert runtime.retention_redaction(redacted, *args) == (digest, None)
    with pytest.raises(RuntimeError, match="scope differs"):
        runtime.retention_redaction(source, "a" * 64, *args[1:])
    with pytest.raises(RuntimeError, match="proof differs"):
        runtime.retention_redaction(redacted, *args[:2], "b" * 64, args[-1])
    with pytest.raises(RuntimeError, match="coexist"):
        runtime.retention_redaction(dict(redacted, content=DOC.content), *args)


def test_dispatch_and_settlement_require_one_exact_binding_and_one_matching_document():
    runtime = engine()
    binding = {"bank_id": "bank", "operation_id": "operation"}
    sent = event(2, "MEMORY_DREAM_DISPATCH_BOUND", "memory_dream_dispatched", "waiting_for_proof", 0, binding)
    job = SimpleNamespace(document=DOC)
    batch = SimpleNamespace(jobs=(job,), state=SimpleNamespace(thread_id="memory-dream:" + HASH))
    receipt = MemoryRetentionReceipt("bank", DOC.document_id, HASH, "not_selected", 0, "operation")
    assert runtime.retention_dispatch(()) is None
    assert runtime.retention_settlement(batch, (sent,), receipt) == (
        job, {**binding, "document_id": DOC.document_id, "batch_thread_id": batch.state.thread_id}
    )
    assert sent.payload["data"] == {"bank_id": "bank", "operation_id": "operation"}
    with pytest.raises(RuntimeError, match="multiple bindings"):
        runtime.retention_dispatch((sent, sent))
    for value in (None, {}, dict(binding, operation_id=""), dict(binding, source="other")):
        with pytest.raises(RuntimeError, match="binding is invalid"):
            runtime.retention_dispatch((replace(sent, payload={"data": value}),))
    for other in (replace(receipt, operation_id="other"), replace(receipt, content_sha256="b" * 64)):
        with pytest.raises(RuntimeError, match="immutable operation/source"):
            runtime.retention_settlement(batch, (sent,), other)
    batch.jobs = (job, job)
    with pytest.raises(RuntimeError, match="immutable operation/source"):
        runtime.retention_settlement(batch, (sent,), receipt)


def test_undispatched_cancellation_cannot_race_a_new_dispatch(postgres_engine, tmp_path):
    from tests.postgres.test_dream_memory_handoff import NOW, _case, _dream, _queue

    outbox, installation = _case(postgres_engine, tmp_path)
    jobs = _queue(outbox, _dream(installation, "race"))
    batch = outbox.prepare_dream_batch(jobs, now=NOW)
    assert batch is not None
    binding = {"bank_id": "bank", "operation_id": "operation"}
    changed = False

    def dispatch_after_read(connection, cursor, statement, parameters, context, executemany):
        nonlocal changed
        if not changed and "history_payload" in statement and statement.lstrip().startswith("SELECT"):
            changed = True
            outbox.bind_dream_operation(batch, **binding, now=NOW)

    sql_event.listen(postgres_engine, "after_cursor_execute", dispatch_after_read)
    try:
        with pytest.raises(CheckpointConflict, match="revision changed"):
            outbox.cancel_undispatched_dream_batch(batch.state.thread_id, now=NOW)
    finally:
        sql_event.remove(postgres_engine, "after_cursor_execute", dispatch_after_read)
    assert changed and outbox.matches_dream_dispatch(batch, binding)
    with pytest.raises(RuntimeError, match="must settle"):
        outbox.cancel_undispatched_dream_batch(batch.state.thread_id, now=NOW)
