"""Cross-check scheduling and durable transitions without external providers."""

from dataclasses import replace
from queue import Empty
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
    if not hasattr(extension, "MEMORY_BACKGROUND_VERSION"):
        pytest.skip("needs native background memory support")
    assert extension is module._background
    assert extension.MEMORY_BACKGROUND_VERSION == 1
    return extension


def test_idle_delays_reset_on_activity_without_replaying_errors(native):
    def run(backend):
        waits, events = [], []
        outcomes = iter((False, None, "idle", "no_work", (), 0, False, None, None, "done", False))

        def callback():
            events.append("step")
            return next(outcomes)

        def wait(seconds):
            waits.append(seconds)
            return len(waits) == 11

        worker: Any = module.HindsightColdPathWorker(cast(Any, object()), service_tasks=(callback,))
        worker._stop = SimpleNamespace(is_set=lambda: False, wait=wait)
        backend.memory_services(worker, None)
        return waits, events
    observed = run(native)
    assert observed == run(source)
    assert observed[0] == [1, 1, 1, 2, 3, 4, 5, 6, 6, 1, 1]


def test_empty_polls_back_off_and_ignore_old_stop_sentinel(native):
    def run(backend):
        timeouts = []
        worker: Any = module.HindsightColdPathWorker(cast(Any, object()))

        def get(block=True, timeout=None):
            assert block
            timeouts.append(timeout)
            if len(timeouts) == 12:
                worker._stop.set()
                return None
            if len(timeouts) == 10:
                return None  # Previous stop sentinel, no effect on next generation.
            raise Empty

        worker._queue = SimpleNamespace(get=get, task_done=lambda: None)
        backend.memory_run(worker)
        return timeouts

    assert run(source) == run(native) == [1, 1, 1, 1, 1.5, 2, 2.5, 3, 3.5, 4, 1, 1]


@pytest.mark.parametrize("cut", ["success", "duplicate", "wrong_id", "partial", "sent", "preclaimed", "blocked"])
def test_dream_operation_binds_before_dispatch_and_retries_only_unsettled(native, cut):
    def run(backend):
        events = []
        jobs = tuple(SimpleNamespace(
            document=replace(_document(), document_id=f"telegram:jaap:exchange:{i}", source_ref=str(i), retention_mode="dream"),
            state=SimpleNamespace(
                status="needs_help" if cut == "blocked" and i == 2 else "completed" if i == 0 else "active",
                phase="memory_retaining" if cut == "preclaimed" and i == 1 else "memory_queued",
            ),
        ) for i in range(3))
        batch = SimpleNamespace(
            jobs=jobs, state=SimpleNamespace(thread_id="thread", phase="memory_dream_assigned"),
        )

        def begin(job, **kwargs):
            events.append(("claim", job.document.document_id))
            return job

        def retain(documents):
            assert tuple(job.document for job in jobs) == documents
            events.append("send")
            if cut == "sent":
                raise TimeoutError("provider")
            ids = [doc.document_id for doc in reversed(documents)]
            if cut == "duplicate":
                ids[-1] = ids[0]
            if cut == "wrong_id":
                ids[1] = "unknown"
            return tuple(MemoryRetentionReceipt("bank", doc_id, "a" * 64) for doc_id in ids)

        def succeed(job, receipt, **kwargs):
            events.append(("ack", receipt.document_id))
            if cut == "partial" and job is jobs[1]:
                raise RuntimeError("local receipt")

        def fail(job, error, **kwargs):
            events.append(("retry", job.document.document_id))
            return SimpleNamespace(status="failed")

        outbox = SimpleNamespace(
            prepare_dream_batch=lambda *a, **kw: batch,
            read_dream_batch=lambda *a: batch,
            begin=begin, succeed=succeed, fail=fail,
            bind_dream_operation=lambda *a, **kw: events.append("bind"),
            bind_dream_receipts=lambda *a, **kw: events.append("receipts"),
            finish_dream_batch=lambda *a, **kw: events.append("finish"),
            block_dream_batch=lambda *a, **kw: events.append("blocked"),
        )
        memory = SimpleNamespace(
            dream_operation_identity=lambda docs: ("bank", "operation"),
            retain_dream_conversations=retain,
        )
        worker = module.HindsightColdPathWorker(cast(Any, memory), outbox=cast(Any, outbox), idle_seconds=.01, retry_delay_seconds=0)
        worker._last_activity = 0
        worker._dream_pending = {job.document.document_id: module._RetainJob(job.document, durable_job=job)
                                 for job in jobs}
        backend.memory_dream(worker)
        return events, worker.last_error, tuple(worker._dream_pending), worker._reflection_scopes

    result = run(native)
    assert result == run(source)
    events = result[0]
    if cut == "blocked":
        assert events == ["blocked"]
    else:
        assert events.index("bind") < events.index("send")
        assert events.count("send") == 1
    if cut == "partial":
        assert events[-1] == ("retry", "telegram:jaap:exchange:1")
        assert ("retry", "telegram:jaap:exchange:2") not in events
    if cut in ("duplicate", "wrong_id", "sent"):
        assert "receipts" not in events
