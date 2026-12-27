"""Run a synthetic read against disposable scheduling and admission state, without a model."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

import pytest
import sqlalchemy as sa
from tests.postgres.test_recurring_private_work import _runs, _start, _succeed, _view
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_scheduled_tool_nullability import configured

from eva.adapters.postgres import scheduled_work
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.contracts.timestamps import format_required_utc_timestamp as utc

WATCH = {"action_name": "read_status", "pointer": "/items/0"}
STEP = timedelta(minutes=1)
BASE = "a" * 64
NEW = "b" * 64


class Source:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.initial = {**WATCH, "sha256": BASE, "binding_sha256": "c" * 64}
        self.value: str | Exception = BASE
        self.pins = 0
        self.observed = []
        self.during_read: Callable[[], object] | None = None

    def _outside_transaction(self):
        # A separate connection must be able to acquire the scheduler's exact lock,
        # even if a cancellation arrives during the observation.
        with self.scheduler.engine.begin() as conn:
            assert conn.scalar(
                sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": str(self.scheduler.scope) + self.scheduler.prefix},
            )

    def pin(self, turn, action_name, pointer):
        self._outside_transaction()
        assert (action_name, pointer) == (WATCH["action_name"], WATCH["pointer"])
        self.pins += 1
        return self.initial

    def observe(self, turn, pin):
        self._outside_transaction()
        self.observed.append(dict(pin))
        pin["sha256"] = "modified by fake reader"
        callback, self.during_read = self.during_read, None
        if callback is not None:
            callback()
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def case(database, name):
    service, turn, clock = configured(database, "watch-" + name)
    scheduler = ScheduledOwnerWork(service)
    reader = Source(scheduler)
    service.watch_source = reader
    task = {
        "task": "Check synthetic status",
        "run_at": utc(clock[0] + STEP),
        "repeat_minutes": 1,
        "watch": WATCH,
    }
    return service, turn, clock, scheduler, reader, task


def test_replay_does_not_read_again_and_invalid_watches_never_arm(database):
    service, turn, _, scheduler, source, task = case(database, "arm")
    for watch in (None, {}, {**WATCH, "sha256": NEW}, {**WATCH, "pointer": "bad"}, {**WATCH, "pointer": "/~3"}):
        with pytest.raises(ValueError):
            scheduler.schedule(turn, request_key="one", request=dict(task, watch=watch))
    with pytest.raises(ValueError):
        scheduler.schedule(
            turn, request_key="one", request={k: v for k, v in task.items() if k != "repeat_minutes"}
        )
    with pytest.raises(ValueError):
        scheduler.schedule(turn, request_key="one", request=dict(task, after_schedule_id="other"))
    with pytest.raises(ValueError):
        scheduler.schedule(replace(turn, conversation_id="voice:test"), request_key="one", request=task)
    assert source.pins == 0
    original = source.initial.copy()
    for changes in (
        {"sha256": "x" * 64},
        {"sha256": True},
        {"binding_sha256": "bad"},
        {"pointer": "/different"},
    ):
        source.initial = {**original, **changes}
        with pytest.raises(ValueError, match="could not be verified"):
            scheduler.schedule(turn, request_key="one", request=task)
    assert not scheduler.list()["schedules"]
    source.initial = original
    first = scheduler.schedule(turn, request_key="one", request=task)
    assert first["watch"] == {**WATCH, "status": "armed", "checked_at": None}
    assert BASE not in str(first)
    pins = source.pins
    source.initial = {}
    assert scheduler.schedule(turn, request_key="one", request=task) == first
    with pytest.raises(ValueError, match="changed during replay"):
        scheduler.schedule(turn, request_key="one", request=dict(task, watch=dict(WATCH, pointer="/items/1")))
    assert source.pins == pins and not source.observed and not _runs(service)


def test_coalescing_failures_prior_result_and_changed_baseline(database):
    service, turn, clock, scheduler, source, task = case(database, "history")
    scheduler.schedule(turn, request_key="one", request=task)
    due = clock[0] + STEP
    assert scheduler.run_once() == "idle" and not source.observed
    clock[0] = due + STEP * 3 + timedelta(seconds=12)
    assert scheduler.run_once() == "unchanged"
    assert _view(service)["run_at"] == utc(due + STEP * 4)
    for i, bad in enumerate((RuntimeError("private source detail"), "wrong", "F" * 64), start=4):
        clock[0] = due + STEP * i
        source.value = bad
        assert scheduler.run_once() == "watch_unavailable"
        view = _view(service)
        assert view["watch"] == {**WATCH, "status": "unavailable", "checked_at": utc(clock[0])}
        assert "private source detail" not in str(view) and not _runs(service)
        assert view["run_at"] == utc(clock[0] + STEP)
    clock[0] += STEP
    source.value = BASE
    assert scheduler.run_once() == "unchanged" and not _runs(service)
    clock[0] += STEP
    source.value = NEW
    assert scheduler.run_once() == "dispatched"
    first = _view(service)
    active = _start(service, clock, first["work_id"])
    assert "Lees deze bron opnieuw" in active.spec.task and WATCH["action_name"] in active.spec.task
    assert BASE not in active.spec.task and NEW not in active.spec.task
    seen = len(source.observed)
    clock[0] = due + STEP * 9
    scheduler.run_once()
    assert len(source.observed) == seen and len(_runs(service)) == 1
    _succeed(service, active, clock, "First result")
    assert scheduler.run_once() == "unchanged"
    assert _view(service)["work_id"] == active.work_id
    clock[0] = due + STEP * 10
    source.value = BASE
    assert scheduler.run_once() == "dispatched"
    second = _start(service, clock, _view(service)["work_id"])
    assert "First result" in second.spec.task and second.work_id != active.work_id
    assert all(pin == source.initial for pin in source.observed)


@pytest.mark.parametrize("event", ["cancel", "concurrent", "authority"])
def test_revision_and_authority_rechecked_after_read(database, event):
    service, turn, clock, scheduler, source, task = case(database, event)
    saved = scheduler.schedule(turn, request_key="one", request=task)
    clock[0] += STEP
    source.value = NEW
    other = ScheduledOwnerWork(service)
    if event == "cancel":
        source.during_read = lambda: other.cancel(saved["schedule_id"])
        assert scheduler.run_once() == "cancelled"
        assert _view(service)["state"] == "cancelled" and not _runs(service)
    elif event == "concurrent":
        source.during_read = other.run_once
        assert scheduler.run_once() == "idle"
        assert _view(service)["watch"]["status"] == "changed" and len(_runs(service)) == 1
    else:
        source.during_read = lambda: setattr(service, "digital_profile", None)
        assert scheduler.run_once() == "blocked" and not _runs(service)


def test_recover_reserved_change_once_without_rereading_or_rebasing(database, monkeypatch):
    service, turn, clock, scheduler, source, task = case(database, "recovery")
    scheduler.schedule(turn, request_key="one", request=task)
    source.value = NEW
    clock[0] += STEP
    transition = scheduled_work.transition_timeline_thread

    def interrupt(*args, **kwargs):
        if kwargs["event_type"] == "SCHEDULED_WORK_ADMITTED":
            raise RuntimeError("interrupted dispatch")
        return transition(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(scheduled_work, "transition_timeline_thread", interrupt)
        with pytest.raises(RuntimeError, match="interrupted dispatch"):
            scheduler.run_once()
    assert _view(service)["state"] == "launching" and len(_runs(service)) == 1
    restarted = ScheduledOwnerWork(service)
    assert restarted.run_once() == "dispatched"
    assert len(_runs(service)) == len(source.observed) == 1
    active = _start(service, clock, _view(service)["work_id"])
    _succeed(service, active, clock, "confirmed")
    clock[0] += STEP
    assert restarted.run_once() == "unchanged" and len(_runs(service)) == 1
