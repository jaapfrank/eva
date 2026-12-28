"""Source-only memory worker. Select once before any outbox or provider action."""

from __future__ import annotations

from datetime import UTC, datetime
from queue import Empty
import time
from typing import Callable

from eva.application.memory import ConversationMemoryDocument, MemoryRetentionReceipt


def memory_services(self, tasks: tuple[Callable[[], object], ...] | None = None) -> None:
    """Advance admitted work and returns independently of memory maintenance.

    A given callback runs serially and owns its durable claims. A slow
    callback is never overlapped with itself or forcibly retried.
    """
    idle_streak = 0
    while not self._stop.is_set():
        did_work = False
        for task in (self._service_tasks if tasks is None else tasks):
            if self._stop.is_set():
                return
            try:
                outcome = task()
                if outcome not in (None, False, "idle", "no_work", ()):
                    did_work = True
            except Exception as error:
                with self._lock:
                    self._last_error = f"{type(error).__name__}: {error}"
        if did_work:
            idle_streak = 0
            wait_seconds = 1.0
        else:
            idle_streak += 1
            if self._idle_seconds >= 5.0 and idle_streak > 3:
                wait_seconds = min(6.0, 1.0 + 1.0 * min(idle_streak - 3, 5))
            else:
                wait_seconds = 1.0
        if self._stop.wait(wait_seconds):
            return


def memory_run(self) -> None:
    base_poll_seconds = min(self._idle_seconds, 1.0)
    empty_streak = 0
    while not self._stop.is_set():
        if self._idle_seconds >= 5.0 and empty_streak > 3:
            poll_seconds = min(4.0, base_poll_seconds * (1.0 + 0.5 * min(empty_streak - 3, 6)))
        else:
            poll_seconds = base_poll_seconds
        try:
            job = self._queue.get(timeout=poll_seconds)
            empty_streak = 0
        except Empty:
            added = False
            if self._outbox is not None:
                try:
                    recovered = self._recover_jobs()
                except Exception as error:
                    with self._lock:
                        self._last_error = f"{type(error).__name__}: {error}"
                    recovered = ()
                for durable_job in recovered:
                    document = getattr(durable_job, "document", None)
                    if not isinstance(document, ConversationMemoryDocument):
                        with self._lock:
                            self._last_error = (
                                "RuntimeError: durable memory outbox returned "
                                "an invalid job"
                            )
                        continue
                    if document.document_id in self._dream_pending:
                        continue
                    self._queue.put_nowait(
                        self._job(document, durable_job=durable_job)
                    )
                    added = True
                if added:
                    empty_streak = 0
                    continue
            empty_streak += 1
            try:
                self._flush_dream_if_idle()
            except Exception as error:
                with self._lock:
                    self._last_error = f"dream memory: {type(error).__name__}: {error}"
                self._stop.wait(self._retry_delay_seconds)
            self._schedule_reflection_if_idle()
            continue
        if job is None:
            self._queue.task_done()
            if self._stop.is_set():
                return
            continue  # A completed previous stop may have left its sentinel queued.
        if job.document.retention_mode == "dream":
            self._queue_dream(job)
            self._queue.task_done()
            continue
        try:
            self._immediate_fenced(job)
        except Exception as error:
            with self._lock:
                self._last_error = f"{type(error).__name__}: {error}"
            if not self._stop.wait(self._retry_delay_seconds):
                self._queue.put_nowait(job)
        finally:
            self._queue.task_done()
        self._schedule_reflection_if_idle()


def memory_immediate(self, job) -> None:
    active_job = job
    if self._outbox is not None:
        try:
            durable_job = self._outbox.begin(
                job.durable_job,
                now=datetime.now(tz=UTC).replace(microsecond=0),
            )
        except Exception as error:
            with self._lock:
                self._last_error = f"{type(error).__name__}: {error}"
            if not self._stop.wait(self._retry_delay_seconds):
                self._queue.put_nowait(job)
            return
        if durable_job is None:
            return
        active_job = self._job(job.document, durable_job=durable_job)
    try:
        self._retain_selected(active_job)
    except Exception as error:  # worker boundary: never kill the chat server
        with self._lock:
            self._last_error = f"{type(error).__name__}: {error}"
        if self._outbox is not None:
            try:
                state = self._outbox.fail(
                    active_job.durable_job,
                    error,
                    now=datetime.now(tz=UTC).replace(microsecond=0),
                )
            except Exception as outbox_error:
                with self._lock:
                    self._last_error = (
                        f"{type(outbox_error).__name__}: {outbox_error}"
                    )
                if not self._stop.wait(self._retry_delay_seconds):
                    self._queue.put_nowait(active_job)
                return
            if getattr(
                state, "status", None
            ) != "needs_help" and not self._stop.wait(
                self._retry_delay_seconds
            ):
                self._queue.put_nowait(
                    # begin() reloads the persisted checkpoint from the job.
                    active_job
                )
        elif job.attempt < 3 and not self._stop.wait(self._retry_delay_seconds):
            self._queue.put_nowait(self._job(job.document, job.attempt + 1))


def memory_dream(self) -> None:
    batch_state = None
    active = []
    stage_started = False
    try:
        now = datetime.now(tz=UTC).replace(microsecond=0)
        candidates = tuple(job.durable_job for job in self._dream_pending.values())
        batch = self._outbox.prepare_dream_batch(candidates, now=now)
        if batch is None:
            self._dream_pending.clear()  # Originals remain in the durable outbox.
            self._read_late_receipts()
            return
        batch_state = getattr(batch, "state", None)
        if batch_state is None:
            raise RuntimeError("dream batch is missing its checkpoint")
        if batch_state.phase in {"memory_dream_receipts_bound", "memory_dream_dispatched"}:
            if self._recover_bound_batch(batch):
                return
        if any(job.state.status == 'needs_help' for job in batch.jobs):
            self._outbox.block_dream_batch(batch_state.thread_id,
                RuntimeError("dream cohort needs help; no new provider dispatch"), now=now)
            return
        if all(job.state.status == 'completed' for job in batch.jobs):
            self._outbox.finish_dream_batch(batch, now=now)
            for job in batch.jobs:
                self._dream_pending.pop(job.document.document_id, None)
            return
        checked = self._outbox.read_dream_batch(batch_state.thread_id)
        if not self._idle_ready():
            return
        retain = getattr(self._memory, "retain_dream_conversations", None)
        if not callable(retain):
            raise RuntimeError("selected memory provider does not support dream batches")
        bank_id, operation_id = self._dream_key(tuple(job.document for job in checked.jobs))
        stage_started = True
        for job in checked.jobs:
            if job.state.status == 'completed':
                continue  # Keep its document in the same native replay.
            # Resume the durable pre-dispatch claim after an interrupted handoff.
            claimed = job if job.state.phase == "memory_retaining" else self._outbox.begin(job, now=now)
            document = getattr(claimed, "document", None)
            if not isinstance(document, ConversationMemoryDocument):
                raise RuntimeError('dream source claim changed')
            active.append(self._job(document, durable_job=claimed))
        # This stage is now started. A later foreground arrival prevents the
        # next stage, but does not burn a retry merely by deferring this one.
        # The exact native operation is durable before its first POST.
        self._outbox.bind_dream_operation(batch, bank_id=bank_id,
            operation_id=operation_id, now=now)
        receipts = retain(tuple(job.document for job in checked.jobs))
        expected = {job.document.document_id: job for job in checked.jobs}
        if (not isinstance(receipts, tuple) or len(receipts) != len(expected)
                or any(not isinstance(receipt, MemoryRetentionReceipt) for receipt in receipts)
                or {receipt.document_id for receipt in receipts} != set(expected)):
            raise RuntimeError('dream provider receipts differ from exact cohort')
        self._outbox.bind_dream_receipts(batch, receipts, now=now)
        claimed_by_id = {job.document.document_id: job for job in active}
        for receipt in receipts:
            job = claimed_by_id.get(receipt.document_id)
            if job is None:
                # A previously acknowledged source is replayed only for
                # exact receipt validation, never re-accounted in storage.
                self._outbox.succeed(expected[receipt.document_id], receipt, now=now)
            else:
                self._accept_retention(job, receipt)
                active.remove(job)
        self._outbox.finish_dream_batch(batch, now=datetime.now(tz=UTC).replace(microsecond=0))
        for job in checked.jobs:
            self._dream_pending.pop(job.document.document_id, None)
    except Exception as error:
        self._dream_failure(error, batch_state, stage_started, active)


def memory_reflect(self) -> None:
    if self._stop.is_set():
        return
    with self._lock:
        if time.monotonic() - self._last_activity < self._idle_seconds:
            return
    if self._storage_budget is not None:
        now = datetime.now(tz=UTC).replace(microsecond=0)
        try:
            expired = self._storage_budget.claim_expired(now=now)
        except Exception as error:
            with self._lock:
                self._last_error = f"{type(error).__name__}: {error}"
            expired = ()
        for expiry_job in expired:
            if self._stop.is_set():
                return
            try:
                self._remove_job(
                    expiry_job,
                    now=datetime.now(tz=UTC).replace(microsecond=0),
                )
            except Exception as error:
                with self._lock:
                    self._last_error = f"{type(error).__name__}: {error}"
    if not self._idle_ready():
        return
    compact = getattr(self._outbox, "compact_day_sources", None)
    if callable(compact):
        # No provider/model call: expire acknowledged prior-day raw text only.
        # The existing cross-process retention fence also serializes forgetting.
        try:
            with self._retention_fence:
                if self._idle_ready():
                    compact(now=datetime.now(tz=UTC).replace(microsecond=0), limit=32)
        except Exception as error:
            with self._lock:
                self._last_error = "day text lifecycle: " + type(error).__name__ + ": " + str(error)
    with self._lock:
        scopes = tuple(self._reflection_scopes)
        self._reflection_scopes.clear()
    for index, (tenant_id, installation_id, principal_id) in enumerate(scopes):
        if not self._idle_ready():
            with self._lock:
                self._reflection_scopes.update(scopes[index:])
            return
        if not self._reflection_has_capacity():
            # Keep sources pending for a later allowance. The installation
            # limit cannot be fixed by reserving every other person's scope.
            # Initiative admission has its own current authority and budget.
            with self._lock:
                self._reflection_scopes.update(scopes[index:])
            break
        if not self._idle_due():
            # The capacity read can block while a conversation arrives.
            with self._lock:
                self._reflection_scopes.update(scopes[index:])
            return
        durably_claimed = False
        try:
            admission = None
            if self._reflection_budget is not None:
                admission = self._reflection_budget.admit_background_reflection(
                    tenant_id=tenant_id,
                    installation_id=installation_id,
                    principal_id=principal_id,
                    now=datetime.now(tz=UTC).replace(microsecond=0),
                )
                admitted = getattr(admission, "admitted", None)
                if not isinstance(admitted, bool):
                    raise RuntimeError(
                        "background reflection budget returned an invalid decision"
                    )
                if not admitted:
                    continue
            # The current reservation may have filled the last allowance.
            # Recheck activity, not budget, after its blocking admission.
            if not self._idle_ready(check_capacity=False):
                with self._lock:
                    self._reflection_scopes.update(scopes[index:])
                return
            claim = getattr(self._outbox, "claim_reflection_scope", None)
            if callable(claim):
                if not claim(tenant_id, installation_id, principal_id,
                             now=datetime.now(tz=UTC).replace(microsecond=0)):
                    continue
                durably_claimed = True
            if not self._idle_due():
                continue  # A durable claim is not evidence of provider completion.
            receipt = self._memory.maintain_person_scope(
                tenant_id, installation_id, principal_id
            )
        except Exception as error:  # retried after the next retained exchange
            with self._lock:
                self._last_error = f"{type(error).__name__}: {error}"
                if not durably_claimed:
                    self._reflection_scopes.add(
                        (tenant_id, installation_id, principal_id)
                    )
            continue
        # A settled provider operation must never be repeated because its
        # local receipt could not be stored. Admission and completion are
        # different facts; the existing timeline records the latter too.
        recorder = getattr(self._reflection_budget, 'record_reflection_completed', None)
        if callable(recorder) and admission is not None:
            try:
                recorder(tenant_id=tenant_id, installation_id=installation_id,
                    principal_id=principal_id, admission=admission, receipt=receipt,
                    now=datetime.now(tz=UTC).replace(microsecond=0))
            except Exception as error:
                with self._lock:
                    self._last_error = f'reflection completion recording failed: {type(error).__name__}'
    for task in self._idle_tasks:
        # Finish an already started stage, then yield before another
        # optional model run or delivery. Durable tasks retain their state.
        if not self._idle_ready():
            return
        try:
            task()
        except Exception as error:
            with self._lock:
                self._last_error = f"{type(error).__name__}: {error}"
    with self._lock:
        self._last_activity = time.monotonic()


def memory_read_late(self) -> None:
    # Called only by the idle worker under both retention/erasure fences.
    find = getattr(self._outbox, "next_blocked_dream", None)
    read = getattr(self._outbox, "read_dream_batch", None)
    if not callable(find) or not callable(read) or time.monotonic() < self._next_receipt_check:
        return
    self._next_receipt_check = time.monotonic() + 300
    thread = find(self._receipt_after)
    if thread:
        self._receipt_after = thread
        self._recover_bound_batch(read(thread))


def memory_recover(self, batch) -> bool:
    """A missing operation before the first receipt is the only safe new dispatch."""

    documents = tuple(job.document for job in batch.jobs)
    self._check_late_storage(documents, datetime.now(UTC))
    matches = getattr(self._outbox, "matches_dream_dispatch", None)
    if not callable(matches):
        raise RuntimeError("dream recovery cannot verify the original operation")
    bank, operation = self._dream_key(documents)
    binding = {"bank_id": bank, "operation_id": operation}
    if not matches(batch, binding):
        raise RuntimeError("dream operation no longer matches the original sources")
    if batch.state.phase == "memory_dream_dispatched":
        settle = getattr(self._memory, "settle_dream_operation", None)
        if not callable(settle):
            raise RuntimeError("dream operation cannot be verified")
        settled = settle(**binding)
        if settled == "not_found":
            self._check_late_storage(documents, datetime.now(UTC))
            return False
        if settled != "completed":
            raise RuntimeError("dream operation has no completed proof")
    self._accept_completed_dream(batch, binding, now=datetime.now(UTC).replace(microsecond=0))
    return True


def memory_accept_completed(self, batch, binding, now: datetime, erasing: str | None = None) -> None:
    read = getattr(self._memory, "read_dream_operation_receipts", None)
    if self._outbox is None or not callable(read):
        raise RuntimeError("dream operation receipts unavailable")
    receipts = read(tuple(job.document for job in batch.jobs), **binding)
    if erasing is None:
        now = datetime.now(UTC).replace(microsecond=0)
        self._check_late_storage((job.document for job in batch.jobs), now)
    expected = {job.document.document_id: job for job in batch.jobs}
    if (not isinstance(receipts, tuple) or len(receipts) != len(expected)
            or any(not isinstance(receipt, MemoryRetentionReceipt) for receipt in receipts)
            or {receipt.document_id for receipt in receipts} != set(expected)):
        raise RuntimeError("settled dream receipts differ from exact cohort")
    self._outbox.bind_dream_receipts(batch, receipts, now=now)
    for receipt in receipts:
        durable = self._outbox.reconcile_dream_receipt(batch, receipt, now=now)
        if durable.document.document_id == erasing or durable.state.status == "completed":
            self._outbox.succeed(durable, receipt, now=now)
        else:
            if not isinstance(durable.document, ConversationMemoryDocument):
                raise RuntimeError("compacted dream source cannot be retained again")
            self._accept_retention(self._job(durable.document, durable_job=durable), receipt)
    self._outbox.finish_dream_batch(batch, now=now)
    for source in batch.jobs:
        self._dream_pending.pop(source.document.document_id, None)


def memory_settle_erasure(self, document_id: str, now: datetime) -> None:
    find = getattr(self._outbox, "dream_batches_for_erasure", None)
    if self._outbox is None or not callable(find):
        return
    batches = find(document_id)
    if not isinstance(batches, tuple):
        raise RuntimeError("invalid dream batch list")
    for state, binding in batches:
        thread_id = state.thread_id
        if state.phase == "memory_dream_cancelled":
            continue
        if binding is None:
            self._outbox.cancel_undispatched_dream_batch(thread_id, now=now)
            continue
        # Stop ordinary recovery before probing a possibly still running remote
        # operation. Forget remains pending if settlement cannot be proven.
        self._outbox.block_dream_batch(thread_id,
            RuntimeError("source erasure requested; settle native operation first"), now=now)
        settled = self._memory.settle_dream_operation(**binding)
        if settled == "not_found":
            self._outbox.cancel_absent_dream_batch(thread_id, **binding, now=now)
        elif settled == "completed":
            if state.phase == "memory_dream_completed":
                continue
            self._accept_completed_dream(self._outbox.read_dream_batch(thread_id), binding,
                                         now=now, erasing=document_id)
        elif settled != "failed":
            raise RuntimeError("native dream operation has not safely settled")
        # A failed, settled operation cannot write again. Its other members stay
        # bound and visibly unresolved, rather than being silently re-extracted.
    self._dream_pending.pop(document_id, None)
