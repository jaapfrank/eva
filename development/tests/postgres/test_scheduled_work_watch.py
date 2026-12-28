"""Run a synthetic read against disposable scheduling and admission state, without a model."""

from __future__ import annotations

import json
from tests.postgres.test_scheduled_tool_nullability import (
    _confirm_private_return, _restart_after_admission, strict_arguments,
)
from eva.application.task_runtime import engine
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.contracts.timestamps import parse_utc_timestamp as stamp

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


DAILY = {"daily_at": "08:00", "timezone": "Europe/Amsterdam", "grace_minutes": None}


@pytest.mark.parametrize("changes", [
    {"daily_at": "8:00"}, {"daily_at": "25:00"}, {"daily_at": "08:60"}, {"daily_at": "08:00 *"},
    {"timezone": ""}, {"timezone": "Invalid/Zone"}, {"timezone": "../localtime"}, {"minutes": 60},
    {"grace_minutes": True}, {"grace_minutes": 0}, {"grace_minutes": 43201}, {"daily_at": None},
])
def test_bad_calendar_rejected(changes):
    with pytest.raises(ValueError):
        engine().schedule_normalize({"run_at": "2026-10-24T06:00:00Z", "repeat_minutes": {**DAILY, **changes}})


@pytest.mark.parametrize(("start", "following", "after"), [
    ("2026-03-28T07:00:00Z", "2026-03-29T06:00:00Z", "2026-03-30T06:00:00Z"),
    ("2026-10-24T06:00:00Z", "2026-10-25T07:00:00Z", "2026-10-26T07:00:00Z"),
])
def test_daily_wall_clock_and_elapsed_intervals_remain_distinct(start, following, after):
    due, next_day = stamp(start), stamp(following)
    assert engine().schedule_next(due, 1440, due) == due + timedelta(days=1) != next_day
    assert engine().schedule_next(due, DAILY, due) == next_day
    assert utc(engine().schedule_next(due, DAILY, next_day)) == after
    request = {"repeat_minutes": {**DAILY, "grace_minutes": 2}}
    assert engine().schedule_window(due, request, next_day - timedelta(seconds=1))["due_count"] == 1
    assert engine().schedule_window(due, request, next_day + timedelta(minutes=2)) == {
        "from_utc": start, "latest_utc": following, "due_count": 2, "expired_count": 1, "decision": "catch_up",
    }


@pytest.mark.parametrize(("first", "transition", "after"), [
    ("2026-03-28T01:30:00Z", "2026-03-29T01:00:00Z", "2026-03-30T00:30:00Z"),
    ("2026-10-24T00:30:00Z", "2026-10-25T00:30:00Z", "2026-10-26T01:30:00Z"),
])
def test_gap_and_repeated_hour_follow_native_cron(first, transition, after):
    rule = {**DAILY, "daily_at": "02:30"}
    request = engine().schedule_normalize({"run_at": transition, "repeat_minutes": rule})
    assert utc(engine().schedule_next(stamp(first), rule, stamp(first))) == transition
    later = stamp(transition) + timedelta(hours=1)
    assert utc(engine().schedule_next(stamp(transition), rule, later)) == after
    assert engine().schedule_window(stamp(first), request, later)["due_count"] == 2
    with pytest.raises(ValueError, match="UTC start"):
        engine().schedule_normalize({**request, "run_at": utc(later)})


def test_daily_tool_approval_recovery_and_private_delivery(database, monkeypatch):
    service, turn, clock = configured(database, "daily-calendar", authority_days=90)
    due = stamp("2026-10-24T06:00:00Z")
    clock[0] = due - timedelta(minutes=1)
    turn = replace(turn, text="Dagelijks om 08:00 in Amsterdam de meetwaarden controleren.",
                   message_id="dashboard:daily", occurred_at=utc(clock[0]))
    PostgresConversationJournal(database, service.conversation_scope).admit(turn)
    actions = PostgresDelegatedWorkActions(database, service)
    args = strict_arguments({
        "task": "Controleer de meetwaarden.", "run_at": utc(due), "repeat_minutes": DAILY,
        "repeat_basis": turn.text, "after_work_id": None, "after_schedule_id": None,
    })
    for edit in ({"repeat_basis": "Every day"}, {"run_at": "2026-10-24T07:00:00Z"}):
        with pytest.raises(ConversationConflict):
            invalid = strict_arguments({**args["schedule"], **edit})
            actions.execute(turn, ConversationActionCall("invalid", "schedule_digital_work", json.loads(json.dumps(invalid))))
    assert not ScheduledOwnerWork(service).list()["schedules"]
    call = ConversationActionCall("daily", "schedule_digital_work", json.loads(json.dumps(args)))
    receipt = actions.execute(turn, call)
    assert actions.execute(turn, call) == receipt
    assert _view(service)["repeat_minutes"] == DAILY
    clock[0] = due
    work_id = _restart_after_admission(service, clock, monkeypatch)
    assert _view(service)["run_at"] == "2026-10-25T07:00:00Z"
    _succeed(service, _start(service, clock, work_id), clock, "Resultaat dag een")
    _confirm_private_return(database, service, turn, clock, work_id, "Resultaat dag een")
    clock[0] = stamp("2026-10-25T06:59:59Z")
    assert ScheduledOwnerWork(service).run_once() == "idle"
    clock[0] += timedelta(seconds=1)
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    assert len(_runs(service)) == 2 and _view(service)["run_at"] == "2026-10-26T07:00:00Z"


def test_daily_watch_skips_stale_then_handles_unchanged_and_changed(database):
    service, turn, clock = configured(database, "daily-watch", authority_days=300)
    due = stamp("2027-03-26T07:00:00Z")
    clock[0] = due - timedelta(minutes=1)
    scheduler = ScheduledOwnerWork(service)
    reader = Source(scheduler)
    service.watch_source = reader
    scheduler.schedule(turn, request_key="one", request={
        "task": "Inspect status", "run_at": utc(due), "repeat_minutes": {**DAILY, "grace_minutes": 5},
        "watch": WATCH,
    })
    clock[0] = due + timedelta(minutes=5, seconds=1)
    assert scheduler.run_once() == "skipped"
    assert not reader.observed and _view(service)["run_at"] == "2027-03-27T07:00:00Z"
    clock[0] = stamp("2027-03-27T07:00:00Z")
    assert scheduler.run_once() == "unchanged"
    assert _view(service)["run_at"] == "2027-03-28T06:00:00Z"
    clock[0] = stamp("2027-03-30T06:05:00Z")
    reader.value = NEW
    assert scheduler.run_once() == "dispatched"
    view = _view(service)
    assert view["catch_up"]["due_count"] == 3 and view["catch_up"]["expired_count"] == 2
    assert len(_runs(service)) == 1 and view["run_at"] == "2027-03-31T06:00:00Z"
