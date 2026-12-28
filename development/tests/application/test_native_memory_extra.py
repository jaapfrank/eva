"""Test native receipt recovery and erasure at every durable boundary."""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, cast

import pytest

from eva.application import memory_background as module
from eva.application.memory import MemoryRetentionReceipt
from tests.application.test_memory_background import _document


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


PENDING = tuple(f"telegram:jaap:exchange:{i}" for i in range(3))
CHECKS = ["check"] * 3
PROOF = ["bind", "success-2", "mark-1", "success-1"]
INVALID_RECEIPTS = "settled dream receipts differ from exact cohort"


@pytest.mark.parametrize("case", ["completed", "bound"])
def test_completed_recovery_records_only_outstanding_sources(case):
    result, calls, pending = _exercise(case, False)
    settle = [] if case == "bound" else ["settle"]
    assert result is True and not pending
    assert calls == CHECKS + settle + ["read"] + CHECKS + PROOF + ["mark-0", "success-0", "finish"]


@pytest.mark.parametrize("case,expected,after_check", [
    ("failed", "dream operation has no completed proof", ["settle"]),
    ("processing", "dream operation has no completed proof", ["settle"]),
    ("not_found", False, ["settle"] + CHECKS),
    ("mismatch", "dream operation no longer matches the original sources", []),
    ("revoked", "dream storage is no longer available", ["settle", "read", "check"]),
    *((case, INVALID_RECEIPTS, ["settle", "read"] + CHECKS) for case in ("missing", "foreign", "duplicate")),
])
def test_unproven_recovery_leaves_the_queue_intact(case, expected, after_check):
    result, calls, pending = _exercise(case, False)
    assert result == expected and calls == CHECKS + after_check and pending == PENDING


@pytest.mark.parametrize("case,expected,calls,pending", [
    ("completed", None, ["block", "settle", "read"] + PROOF + ["success-0", "finish"], ()),
    ("failed", None, ["block", "settle"], PENDING[1:]),
    ("processing", "native dream operation has not safely settled", ["block", "settle"], PENDING),
    ("unbound", None, ["cancel"], PENDING[1:]),
    ("not_found", None, ["block", "settle", "absent"], PENDING[1:]),
    *((case, INVALID_RECEIPTS, ["block", "settle", "read"], PENDING)
      for case in ("missing", "foreign", "duplicate")),
])
def test_erasure_never_marks_the_erased_source_retained(case, expected, calls, pending):
    assert _exercise(case, True) == (expected, calls, pending)


def test_late_poll_advances_before_failed_read(monkeypatch):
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


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("replayed,count", [(True, 0), (False, 1), (False, 2), (True, 1), (False, 0), (False, 3)])
def test_erasure_receipts_enforce_source_count_and_replay(raw, replayed, count):
    receipt = SimpleNamespace(
        operation_sha256="a" * 64, principal_sha256="b" * 64,
        message_sha256=sha256(b"message").hexdigest(),
        document_sha256=sha256(b"document").hexdigest(),
        replayed=replayed, redacted_event_count=count,
    )
    validate = module.HindsightColdPathWorker._validate_erasure_receipt
    kwargs: dict[str, Any] = dict(operation_sha256="a" * 64, principal_sha256="b" * 64, raw=raw)
    source = "message" if raw else "document"
    if (replayed, count) in ((True, 0), (False, 1)) or (raw and not replayed and count == 2):
        validate(receipt, source=source, **kwargs)
    else:
        with pytest.raises(RuntimeError, match="erasure receipt is invalid"):
            validate(receipt, source=source, **kwargs)
    with pytest.raises(RuntimeError, match="erasure receipt is invalid"):
        validate(receipt, source="different", **kwargs)
