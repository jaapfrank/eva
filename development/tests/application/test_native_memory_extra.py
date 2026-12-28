"""Cross-check late proofs and erasure against the source-only worker."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from eva.application import memory_background as module
from eva.application import memory_background_compat as source
from eva.application.memory import MemoryRetentionReceipt
from tests.application.test_memory_background import _document


@pytest.fixture
def native():
    extension = pytest.importorskip("eva_text_rs")
    if not hasattr(extension, "MEMORY_RECOVERY_VERSION"):
        pytest.skip("needs native memory recovery")
    assert module._recovery is extension
    assert extension.MEMORY_RECOVERY_VERSION == 1
    return extension


def _exercise(case, erasing):
    calls = []
    docs = tuple(replace(_document(), source_ref=str(i), document_id=f"telegram:jaap:exchange:{i}",
                         retention_mode="dream") for i in range(3))
    jobs = {doc.document_id: SimpleNamespace(
        document=doc, state=SimpleNamespace(status="completed" if i == 2 else "active")
    ) for i, doc in enumerate(docs)}
    phase = "memory_dream_receipts_bound" if case == "bound" else "memory_dream_dispatched"
    state = SimpleNamespace(phase=phase, thread_id="thread")
    batch = SimpleNamespace(jobs=tuple(jobs.values()), state=state)
    binding = {"bank_id": "bank", "operation_id": "operation"}
    at = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)

    def settle(**kw):
        assert kw == binding
        calls.append("settle")
        return case if case in {"not_found", "failed", "processing"} else "completed"

    def read(documents, **kw):
        assert kw == binding and documents == docs
        calls.append("read")
        ids = [doc.document_id for doc in reversed(documents)]
        if case == "duplicate":
            ids[-1] = ids[0]
        if case == "missing":
            ids.pop()
        if case == "foreign":
            ids[1] = "unknown"
        return tuple(MemoryRetentionReceipt("bank", doc_id, "c" * 64) for doc_id in ids)

    def accept(doc, **kw):
        calls.append("check")
        return case != "revoked" or "read" not in calls

    def mark(doc, receipt, **kw):
        assert doc.document_id == receipt.document_id
        calls.append("mark-" + doc.source_ref)

    def succeed(job, receipt, *, now):
        assert job.document.document_id == receipt.document_id
        if erasing:
            assert now == at or job.document == docs[1]
        calls.append("success-" + job.document.source_ref)

    def absent(thread, *, now, **kw):
        assert thread == state.thread_id and kw == binding and now == at
        calls.append("absent")

    outbox = SimpleNamespace(
        matches_dream_dispatch=lambda bound, key: bound is batch and key == binding and case != "mismatch",
        bind_dream_receipts=lambda *a, **kw: calls.append("bind"),
        reconcile_dream_receipt=lambda b, receipt, **kw: jobs[receipt.document_id],
        finish_dream_batch=lambda *a, **kw: calls.append("finish"),
        read_dream_batch=lambda thread: batch,
        dream_batches_for_erasure=lambda key: ((state, binding if case != "unbound" else None),),
        block_dream_batch=lambda *a, **kw: calls.append("block"),
        cancel_undispatched_dream_batch=lambda *a, **kw: calls.append("cancel"),
        cancel_absent_dream_batch=absent,
        succeed=succeed,
    )
    memory = SimpleNamespace(dream_operation_identity=lambda items: ("bank", "operation"),
                             read_dream_operation_receipts=read, settle_dream_operation=settle)
    storage = SimpleNamespace(can_accept_late_receipt=accept, mark_retained=mark)
    worker = module.HindsightColdPathWorker(cast(Any, memory), outbox=cast(Any, outbox),
                                            storage_budget=cast(Any, storage))
    worker._dream_pending = {key: module._RetainJob(job.document, durable_job=job) for key, job in jobs.items()}
    try:
        if erasing:
            result = worker._settle_dream_erasure(document_id=docs[0].document_id, now=at)
        else:
            result = worker._recover_bound_batch(batch)
    except RuntimeError as error:
        result = str(error)
    return result, calls, tuple(worker._dream_pending)


@pytest.mark.parametrize("erasing,case", [
    (False, "completed"), (False, "failed"), (False, "processing"), (False, "bound"),
    (False, "not_found"), (False, "mismatch"), (False, "revoked"), (False, "missing"),
    (False, "foreign"), (False, "duplicate"), (True, "completed"), (True, "failed"),
    (True, "processing"), (True, "unbound"), (True, "not_found"), (True, "missing"),
])
def test_recovery_and_erasure_have_exactly_the_same_effects(native, monkeypatch, erasing, case):
    actual = _exercise(case, erasing)
    monkeypatch.setattr(module, "_recovery", source)
    assert actual == _exercise(case, erasing)
    result, calls, pending = actual
    if case in ("missing", "foreign", "duplicate", "mismatch", "revoked", "processing"):
        assert isinstance(result, str) and "bind" not in calls and len(pending) == 3
    if case == "bound":
        assert "settle" not in calls
    if case == "completed":
        assert ("mark-0" in calls) != erasing
        assert "mark-1" in calls and "mark-2" not in calls
        assert not pending and calls[-1] == "finish"
    if case == "not_found" and not erasing:
        assert result is False and calls.count("check") == 6


def test_late_poll_advances_before_failed_read(native, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    find = []
    def lookup(after):
        find.append(after)
        return "blocked" if not after else None
    def fail(thread):
        raise RuntimeError("offline")

    outbox = SimpleNamespace(next_blocked_dream=lookup, read_dream_batch=fail)
    worker = module.HindsightColdPathWorker(cast(Any, object()), outbox=cast(Any, outbox))
    with pytest.raises(RuntimeError, match="offline"):
        worker._read_late_receipts()
    clock[0] += 299
    worker._read_late_receipts()
    assert find == [""]
    clock[0] += 1
    worker._read_late_receipts()
    assert find == ["", "blocked"]
