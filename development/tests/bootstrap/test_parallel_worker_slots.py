"""Separate execution slots share a single idle queue check."""
from __future__ import annotations

import asyncio
from collections import Counter
import pytest

from eva.bootstrap.delegated_work_service import DelegatedWorkService, DelegatedWorkServiceSettings
from eva.bootstrap.worker_liveness import MAX_WORKER_LANES


def settings(lanes):
    return DelegatedWorkServiceSettings.from_environment({
        "EVA_RUNTIME_TENANT_ID": "tenant", "EVA_RUNTIME_INSTALLATION_ID": "installation",
        "EVA_DELEGATED_WORKER_ID": "worker", "EVA_DATABASE_DSN_FILE": "/run/db",
        "EVA_DELEGATED_WORK_CONCURRENCY": str(lanes),
    })


def pool(workers):
    return DelegatedWorkService(workers[0], additional_workers=tuple(workers[1:]), poll_interval_seconds=0.05)


def test_bounded_distinct_workers():
    for lanes in (1, 6, MAX_WORKER_LANES):
        assert settings(lanes).concurrency == lanes
    for invalid in (0, 1 + MAX_WORKER_LANES, "bad", 1.5):
        with pytest.raises((ValueError, RuntimeError)):
            settings(invalid)
    duplicate = object()
    with pytest.raises(ValueError):
        pool([object(), duplicate, duplicate])
    with pytest.raises(ValueError):
        pool([object() for _ in range(MAX_WORKER_LANES + 1)])


def test_empty_queue_does_not_poll_per_slot_or_hold_up_shutdown():
    async def scenario():
        polls = Counter()
        observed = asyncio.Event()
        stops = []

        class Empty:
            async def run_once(self, *, cancellation_event, on_claim):
                polls[self] += 1
                stops.append(cancellation_event)
                observed.set()
                return "idle"

        service = asyncio.create_task(pool([Empty() for _ in range(6)]).serve())
        await asyncio.wait_for(observed.wait(), timeout=1)
        # All six coroutines get a turn. Only one should have polled.
        await asyncio.sleep(0)
        assert sum(polls.values()) == 1
        stops[0].set()
        assert await asyncio.wait_for(service, timeout=1) == "stopped"
        assert sum(polls.values()) == 1
    asyncio.run(scenario())


def test_slots_refill_after_per_task_failure_and_stop_as_a_group():
    async def scenario():
        active = set()
        finished = []
        calls = 0

        class Busy:
            async def run_once(self, *, cancellation_event, on_claim):
                nonlocal calls
                calls += 1
                assert self not in active
                active.add(self)
                on_claim()
                if calls == 1:
                    active.remove(self)
                    return "failed"
                if len(active) == 6:
                    cancellation_event.set()
                await cancellation_event.wait()
                active.remove(self)
                finished.append(self)
                return "stopped"

        workers = [Busy() for _ in range(6)]
        assert await asyncio.wait_for(pool(workers).serve(), timeout=2) == "stopped"
        assert calls == 7 and set(finished) == set(workers) and not active
    asyncio.run(scenario())


def test_once_remains_one_attempt_across_all_slots():
    seen = []
    class OneShot:
        async def run_once(self, *, cancellation_event):
            seen.append(self)
            return "idle"
    slots = [OneShot() for _ in range(6)]
    assert asyncio.run(pool(slots).serve(once=True)) == "completed"
    assert seen == [slots[0]]
