"""One-shot worker that couples Eva's durable fence to Pydantic AI execution."""

from __future__ import annotations
from eva.contracts.timestamps import parse_utc_timestamp as _parse_timestamp

import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Literal, Protocol

from eva.adapters.postgres.delegated_work import (
    DelegatedWorkCall,
    DelegatedWorkConflict,
    DelegatedWorkReleaseSelector,
    PostgresDelegatedWorkStore,
)
from eva.adapters.subagents.tool_free_child import ToolFreeChildOutcome
from eva.contracts.delegated_work import DelegatedWorkSpec


class ChildRunner(Protocol):
    async def run(
        self,
        spec: DelegatedWorkSpec,
        *,
        call_id: str,
        cancellation_event: object | None = None,
    ) -> ToolFreeChildOutcome: ...


WorkerDisposition = Literal[
    "idle",
    "succeeded",
    "failed",
    "ambiguous",
    "stopped",
    "crashed_before_call",
    "crashed_after_call",
]
FaultPoint = Literal["after_claim", "after_call_started"]


class DelegatedWorkWorker:
    """Execute at most one claimed task; never infer work outside PostgreSQL."""

    def __init__(
        self,
        store: PostgresDelegatedWorkStore,
        runner: ChildRunner,
        *,
        worker_id: str,
        release: DelegatedWorkReleaseSelector | tuple[DelegatedWorkReleaseSelector, ...],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._runner = runner
        self._worker_id = worker_id
        self._releases = release if isinstance(release, tuple) else (release,)
        if not 1 <= len(self._releases) <= 4:
            raise ValueError("worker supports at most four configured releases")
        from eva.application.task_runtime import engine as task_engine

        self._release_orders = task_engine().worker_release_orders(len(self._releases))
        self._release_index = 0
        self._clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0))

    async def run_once(
        self,
        *,
        fault_after: FaultPoint | None = None,
        on_claim: Callable[[], None] | None = None,
        cancellation_event: asyncio.Event | None = None,
    ) -> WorkerDisposition:
        if cancellation_event is not None and cancellation_event.is_set():
            return "idle"
        claim = None
        for index in self._release_orders[self._release_index]:
            # Keep the event loop responsive to other calls, stop events and
            # health probes while this slot waits for PostgreSQL.
            claim = await asyncio.to_thread(self._store.claim_next, worker_id=self._worker_id,
                release=self._releases[index], now=self._now())
            if claim is not None:
                self._release_index = (index + 1) % len(self._releases)
                break
        if claim is None:
            return "idle"
        if on_claim is not None:
            on_claim()
        if fault_after == "after_claim":
            return "crashed_before_call"
        # Let a process stop requested while claim_next was committing become
        # observable before the durable, non-repeatable model-call fence.
        await asyncio.sleep(0)
        # A graceful process stop after the lease but before the durable call fence
        # leaves the admitted task reclaimable when this short lease expires.
        if cancellation_event is not None and cancellation_event.is_set():
            return "crashed_before_call"
        call = await asyncio.to_thread(self._store.start_call, claim, now=self._now())
        if call is None:
            return "idle"
        if fault_after == "after_call_started":
            return "crashed_after_call"

        active_cancellation = asyncio.Event()
        cancellation_watcher = asyncio.create_task(
            self._watch_cancellation(
                call,
                active_cancellation=active_cancellation,
                process_cancellation=cancellation_event,
            )
        )
        try:
            outcome = await self._runner.run(
                call.spec,
                call_id=call.call_id,
                cancellation_event=active_cancellation,
            )
        finally:
            cancellation_watcher.cancel()
            with suppress(asyncio.CancelledError):
                await cancellation_watcher
        if await asyncio.to_thread(self._store.stop_requested, call):
            await asyncio.to_thread(self._store.record_stopped, call, usage=outcome.usage, now=self._now())
            return "stopped"
        if outcome.result is not None:
            completed_at = _parse_timestamp(outcome.result.completed_at)
            try:
                await asyncio.to_thread(self._store.record_success, call, outcome.result, now=completed_at)
            except DelegatedWorkConflict:
                if not await asyncio.to_thread(self._store.stop_requested, call):
                    raise
                await asyncio.to_thread(self._store.record_stopped, call, usage=outcome.usage, now=self._now())
                return "stopped"
            return "succeeded"
        assert outcome.error_fingerprint is not None
        ambiguous = outcome.status in {
            "cancelled",
            "timed_out",
            "provider_transient",
            "provider_unavailable",
            "internal_error",
        }
        # A 429 rejects the next model request before it produces an action.
        # Earlier tool receipts remain immutable and resume still reconciles them;
        # other provider failures/timeouts retain the conservative unknown state.
        if outcome.status == "provider_transient" and outcome.provider_status_code == 429:
            ambiguous = False
        try:
            await asyncio.to_thread(self._store.record_failure, call,
                usage=outcome.usage,
                error_code=outcome.status,
                error_fingerprint=outcome.error_fingerprint,
                ambiguous=ambiguous,
                now=self._now(),
                **({"failure_report": outcome.failure_report} if outcome.failure_report is not None else {}),
            )
        except DelegatedWorkConflict:
            if not await asyncio.to_thread(self._store.stop_requested, call):
                raise
            await asyncio.to_thread(self._store.record_stopped, call, usage=outcome.usage, now=self._now())
            return "stopped"
        return "ambiguous" if ambiguous else "failed"

    async def _watch_cancellation(
        self,
        call: DelegatedWorkCall,
        *,
        active_cancellation: asyncio.Event,
        process_cancellation: asyncio.Event | None,
    ) -> None:
        while not active_cancellation.is_set():
            if process_cancellation is not None and process_cancellation.is_set():
                active_cancellation.set()
                return
            if await asyncio.to_thread(self._store.stop_requested, call):
                active_cancellation.set()
                return
            checker = getattr(self._store, "execution_authority_current",
                getattr(self._store, "household_authority_current", None))
            if checker is not None and not await asyncio.to_thread(checker, call):
                active_cancellation.set()
                return
            await asyncio.sleep(0.05)

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None or value.microsecond:
            raise RuntimeError("delegated worker clock must return aware whole seconds")
        return value.astimezone(UTC)


__all__ = ["DelegatedWorkWorker", "WorkerDisposition"]
