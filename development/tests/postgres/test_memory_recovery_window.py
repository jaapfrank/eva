"""A worker may omit duplicate hydration, never checkpoint or cohort checks."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

from sqlalchemy import event

from eva.adapters.postgres.memory_outbox import DurableMemoryRetentionJob
from tests.postgres.test_dream_memory_handoff import NOW, _case, _dream, _receipt, _worker


def test_buffered_sources_avoid_content_reads_and_include_new_revisions(postgres_engine, tmp_path):
    outbox, installation = _case(postgres_engine, tmp_path)
    buffered = tuple(outbox.enqueue(_dream(installation, f"source-{i}")) for i in range(6))
    worker = _worker(outbox, buffered, object())
    counts = []

    def count(*args):
        counts.append(1)

    event.listen(postgres_engine, "before_cursor_execute", count)
    try:
        assert set(job.state.thread_id for job in outbox.pending()) == {job.state.thread_id for job in buffered}
        full = len(counts)
        counts.clear()
        # A partial page and a single source require the same scoped reads.
        assert len(outbox.pending(limit=1)) == 1
        assert len(counts) == full
        counts.clear()
        assert worker._recover_jobs() == ()
        assert len(counts) < full
    finally:
        event.remove(postgres_engine, "before_cursor_execute", count)

    # A revision change or a new message must escape the duplicate filter.
    peer, _ = _case(postgres_engine, tmp_path)
    claimed = peer.begin(buffered[2], now=NOW)
    assert claimed is not None
    peer.fail(claimed, TimeoutError("test"), now=NOW)
    extra = peer.enqueue(_dream(installation, "extra"))
    workers = worker._recover_jobs()
    assert isinstance(workers, tuple)
    assert len(workers) == 2
    recovered = {job.state.thread_id for job in workers if isinstance(job, DurableMemoryRetentionJob)}
    assert recovered == {claimed.state.thread_id, extra.state.thread_id}
    assert [job for job in outbox.pending() if job in workers] == list(workers)
    other = replace(buffered[0], document=replace(buffered[0].document, installation_id="other"))
    assert buffered[0] in outbox.pending_for_recovery((other,))


def test_concurrent_ack_cannot_authorize_stale_worker_dispatch(postgres_engine, tmp_path):
    outbox, installation = _case(postgres_engine, tmp_path)
    peer, _ = _case(postgres_engine, tmp_path)
    buffered = outbox.enqueue(_dream(installation, "source"))
    worker = _worker(outbox, (buffered,), object())
    selected, resume = Event(), Event()

    def hold_snapshot(conn, cursor, statement, parameters, context, many):
        if not selected.is_set() and "ORDER BY" in statement and "operational_checkpoints" in statement:
            selected.set()
            assert resume.wait(5)

    event.listen(postgres_engine, "after_cursor_execute", hold_snapshot)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            recover = pool.submit(worker._recover_jobs)
            try:
                assert selected.wait(5)
                claimed = peer.begin(buffered, now=NOW)
                assert claimed is not None
                peer.succeed(claimed, _receipt(buffered.document), now=NOW)
            finally:
                resume.set()
            assert recover.result(5) == ()
    finally:
        event.remove(postgres_engine, "after_cursor_execute", hold_snapshot)
    worker._flush_dream_if_idle()
    assert not worker._dream_pending
    assert worker.last_error is None
    assert outbox.pending() == ()
