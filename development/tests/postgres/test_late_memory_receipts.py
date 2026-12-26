from datetime import timedelta
from types import SimpleNamespace

import pytest

from tests.postgres.test_dream_memory_handoff import NOW, _case, _dream, _queue, _receipt, _worker


@pytest.mark.parametrize("cut", ["blocked", "bound", "partial", "different", "erasure", "missing", "dispatched", "bound_expired"])
def test_late_proof_never_redispatches(postgres_engine, tmp_path, cut):
    out, installation = _case(postgres_engine, tmp_path)
    docs = tuple(_dream(installation, k) for k in ("one", "two"))
    batch = out.prepare_dream_batch(_queue(out, *docs), now=NOW)
    assert batch is not None
    thread = batch.state.thread_id
    out.bind_dream_operation(batch, bank_id="bank", operation_id="operation", now=NOW)
    for job in batch.jobs:
        if cut == "dispatched":
            assert out.begin(job, now=NOW) is not None
            continue
        for i in range(3):
            attempt = out.begin(job, now=NOW)
            assert attempt is not None
            out.fail(attempt, TimeoutError("timeout"), now=NOW)
    if cut != "dispatched":
        out.block_dream_batch(thread, TimeoutError("timeout"), now=NOW)
    receipts = tuple(_receipt(doc, i) for i, doc in enumerate(docs))
    if cut in ("bound", "partial", "bound_expired"):
        out.bind_dream_receipts(batch, receipts, now=NOW)
        if cut == "partial":
            first = out.reconcile_dream_receipt(batch, receipts[0], now=NOW)
            out.succeed(first, receipts[0], now=NOW)
    reads = []
    def fetch(documents, **binding):
        reads.append(binding)
        return receipts[:1] if cut == "missing" else receipts
    memory = SimpleNamespace(
        dream_operation_identity=lambda docs: ("bank", "wrong" if cut == "different" else "operation"),
        read_dream_operation_receipts=fetch,
        settle_dream_operation=lambda **kw: "completed",
        retain_dream_conversations=lambda *_: pytest.fail("unexpected redispatch"))
    storage = SimpleNamespace(
        can_accept_late_receipt=lambda doc, **kw: cut not in ("erasure", "bound_expired"),
        mark_retained=lambda *a, **kw: None)
    # Bound sources must not enter the ordinary subscription fallback queue.
    assert out.pending() == ()
    worker = _worker(out, (), memory, storage_budget=storage)
    worker._flush_dream_if_idle()
    worker._flush_dream_if_idle()
    assert len(reads) == (0 if cut in ("different", "erasure", "bound_expired") else 1)
    final = out.read_dream_batch(thread)
    if cut in ("different", "erasure", "missing", "bound_expired"):
        assert final.state.status == "needs_help"
        assert all(j.state.status == "needs_help" for j in final.jobs)
    else:
        assert final.state.status == "completed"
        assert {j.state.phase for j in final.jobs} == {"memory_retained", "memory_not_selected"}
    for job in final.jobs:
        events = out._timeline.events(job.state.thread_id)
        assert sum(e.event_type == "MEMORY_RETAIN_ATTEMPTED" for e in events) == (1 if cut == "dispatched" else 3)


def test_source_timestamp_ahead_of_worker_does_not_break_history(postgres_engine, tmp_path):
    out, installation = _case(postgres_engine, tmp_path)
    doc = _dream(installation, "clock", occurred_at=(NOW + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    job = out.enqueue(doc)
    for i in range(2):
        pending = out.begin(job, now=NOW)
        assert pending is not None
        if not i:
            out.fail(pending, TimeoutError(), now=NOW)
        else:
            out.succeed(pending, _receipt(doc), now=NOW)
    events = out._timeline.events(job.state.thread_id)
    assert len(events) == 5 and all(e.occurred_at == NOW + timedelta(seconds=5) for e in events)


@pytest.mark.parametrize("native", ["not_found", "failed", "processing"])
def test_crash_before_ack_only_retries_absent_operation(postgres_engine, tmp_path, native):
    out, installation = _case(postgres_engine, tmp_path)
    doc = _dream(installation, "first")
    batch = out.prepare_dream_batch(_queue(out, doc), now=NOW)
    assert batch is not None
    assert out.begin(batch.jobs[0], now=NOW)
    out.bind_dream_operation(batch, bank_id="bank", operation_id="operation", now=NOW)
    sends = []
    memory = SimpleNamespace(
        dream_operation_identity=lambda docs: ("bank", "operation"),
        settle_dream_operation=lambda **kw: native,
        retain_dream_conversations=lambda docs: sends.append(1) or (_receipt(doc),))
    worker = _worker(out, (), memory)
    worker._flush_dream_if_idle()
    assert sends == ([1] if native == "not_found" else [])
    attempts = out._timeline.events(batch.jobs[0].state.thread_id)
    assert sum(e.event_type == "MEMORY_RETAIN_ATTEMPTED" for e in attempts) == 1
    state = out.read_dream_batch(batch.state.thread_id).state
    assert state.status == ("completed" if sends else "needs_help")
    next_job = out.enqueue(_dream(installation, "next"))
    following = out.prepare_dream_batch((next_job,), now=NOW)
    assert following is not None and following.jobs == (next_job,)
