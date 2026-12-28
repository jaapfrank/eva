"""One useful catch-up per private schedule. Never run providers, workers or delivery."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from tests.postgres.test_recurring_private_work import _runs, _start, _succeed, _view
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_scheduled_tool_nullability import configured, strict_arguments
from tests.postgres.test_scheduled_work_watch import NEW, case

from eva.application.task_runtime import engine
from eva.adapters.postgres import scheduled_work
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.conversation import ConversationActionCall
from eva.contracts.timestamps import format_required_utc_timestamp as utc
from eva.contracts.timestamps import parse_utc_timestamp

MINUTE = timedelta(minutes=1)
INTERVAL = {"minutes": 10, "grace_minutes": 2}


def _schedule(service, turn, due, interval=INTERVAL):
    return ScheduledOwnerWork(service).schedule(
        turn, request_key="one", request={
            "task": "Check the latest synthetic readings.", "repeat_minutes": interval, "run_at": utc(due),
        },
    )


@pytest.mark.parametrize("value", [
    {}, {"minutes": 5}, {"minutes": None, "grace_minutes": 1}, {"minutes": 1, "grace_minutes": None},
    {**INTERVAL, "extra": False}, {**INTERVAL, "minutes": True}, {**INTERVAL, "minutes": -1},
    {**INTERVAL, "minutes": 43201}, {**INTERVAL, "grace_minutes": 43201}, {**INTERVAL, "grace_minutes": 0},
    {**INTERVAL, "grace_minutes": False}, {**INTERVAL, "grace_minutes": "1"}, {**INTERVAL, "grace_minutes": 1.0},
])
def test_interval_is_strict(value):
    with pytest.raises(ValueError):
        engine().schedule_normalize({"repeat_minutes": value})


@pytest.mark.parametrize("extra", [{"grace_minutes": 1}, {"after_login": "source"}, {"website_url": "site"}])
def test_private_grace_does_not_change_sign_in_or_accept_a_second_limit(extra):
    with pytest.raises(ValueError):
        engine().schedule_normalize({"repeat_minutes": INTERVAL, **extra})


def test_repeated_local_hour_is_two_real_utc_slots():
    due = parse_utc_timestamp("2026-10-25T00:15:00Z")
    now = parse_utc_timestamp("2026-10-25T01:15:00Z")
    zone = ZoneInfo("Europe/Amsterdam")
    assert due.astimezone(zone).hour == now.astimezone(zone).hour == 2
    assert due.astimezone(zone).fold == 0 and now.astimezone(zone).fold == 1
    window = engine().schedule_window(due, {"repeat_minutes": 60, "grace_minutes": 5}, now)
    assert window == {
        "from_utc": utc(due), "latest_utc": utc(now), "due_count": 2, "expired_count": 1, "decision": "catch_up",
    }


def test_call_preserves_nested_policy_owner_quote_and_replay(database):
    service, turn, clock = configured(database, "catchup-tool")
    turn = replace(turn, text="Every ten minutes, check the latest readings. Skip if over two minutes late.",
                   message_id="dashboard:catchup")
    PostgresConversationJournal(database, service.conversation_scope).admit(turn)
    due = clock[0] + MINUTE
    args = strict_arguments({
        "task": "Check synthetic readings.", "run_at": utc(due),
        "repeat_minutes": INTERVAL, "repeat_basis": turn.text,
        "after_work_id": None, "after_schedule_id": None,
    })
    original = deepcopy(args)
    actions = PostgresDelegatedWorkActions(database, service)
    call = ConversationActionCall("cycle", "schedule_digital_work", {**args})
    receipt = actions.execute(turn, call)
    assert actions.execute(turn, call) == receipt
    assert args == original == receipt.call.arguments
    view = _view(service)
    assert view["repeat_minutes"] == 10 and view["grace_minutes"] == 2 and "catch_up" not in view
    assert not _runs(service)


def test_one_fresh_combined_admission_across_concurrent_ticks_and_restart(database):
    service, turn, clock = configured(database, "catchup-ordinary")
    due = clock[0] + MINUTE
    _schedule(service, turn, due, 10)
    clock[0] = due + 31 * MINUTE
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: ScheduledOwnerWork(service).run_once(), range(2)))
    assert ScheduledOwnerWork(service).run_once() == "idle"
    record, = _runs(service)
    assert record.spec.created_at == utc(clock[0])
    assert "Inhaalronde voor 4" in record.spec.task and utc(due) in record.spec.task
    view = _view(service)
    assert view["catch_up"] == {
        "from_utc": utc(due), "latest_utc": utc(due + 30 * MINUTE),
        "due_count": 4, "expired_count": 0, "decision": "catch_up",
    }
    assert view["run_at"] == utc(due + 40 * MINUTE)


def test_expired_backlog_is_visible_and_boundary_is_inclusive(database):
    service, turn, clock = configured(database, "catchup-skip")
    due = clock[0] + MINUTE
    initial = _schedule(service, turn, due)
    with pytest.raises(ValueError, match="changed during replay"):
        _schedule(service, turn, due, {**INTERVAL, "grace_minutes": 3})
    clock[0] = due + 22 * MINUTE + timedelta(seconds=1)
    assert ScheduledOwnerWork(service).run_once() == "skipped"
    assert ScheduledOwnerWork(service).run_once() == "idle"
    assert not _runs(service)
    saved = _view(service)
    assert saved["catch_up"] == {
        "from_utc": utc(due), "latest_utc": utc(due + 20 * MINUTE),
        "due_count": 3, "expired_count": 3, "decision": "skipped",
    }
    assert saved["run_at"] == utc(due + 30 * MINUTE) and saved["work_id"] is None
    clock[0] = due + 42 * MINUTE
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    assert _view(service)["catch_up"]["expired_count"] == 1
    assert _view(service)["run_at"] == utc(due + 50 * MINUTE)
    assert len(_runs(service)) == 1
    assert ScheduledOwnerWork(service).cancel(initial["schedule_id"])["status"] == "cancelled"
    clock[0] += 60 * MINUTE
    assert ScheduledOwnerWork(service).run_once() == "idle"
    assert _runs(service)[0].state == "stopped"


def test_skipped_watch_preserves_last_confirmed_value_and_checks_time_after_slow_read(database):
    service, turn, clock, scheduler, source, task = case(database, "catchup-slow")
    scheduler.schedule(turn, request_key="watch", request={**task, "repeat_minutes": INTERVAL})
    due = clock[0] + MINUTE
    source.value = NEW
    clock[0] = due + 3 * MINUTE
    assert scheduler.run_once() == "skipped"
    assert not source.observed and not _runs(service)
    assert _view(service)["watch"]["status"] == "armed"
    clock[0] = due + 10 * MINUTE
    source.during_read = lambda: clock.__setitem__(0, due + 13 * MINUTE)
    assert scheduler.run_once() == "skipped"
    assert len(source.observed) == 1 and not _runs(service)
    assert _view(service)["watch"]["status"] == "armed"
    clock[0] = due + 20 * MINUTE
    assert scheduler.run_once() == "dispatched"
    assert len(source.observed) == 2 and len(_runs(service)) == 1
    assert _view(service)["watch"]["status"] == "changed"


@pytest.mark.parametrize("authorized", [False, True])
def test_stale_uncommitted_watch_reservation_requires_a_fresh_read(database, monkeypatch, authorized):
    service, turn, clock, scheduler, source, task = case(database, f"catchup-pending-{authorized}")
    scheduler.schedule(turn, request_key="watch", request={**task, "repeat_minutes": INTERVAL})
    source.value = NEW
    due = clock[0] + MINUTE
    clock[0] = due

    class Interrupted(BaseException):
        pass

    def stop_before_commit(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(service, "_execute", stop_before_commit)
        with pytest.raises(Interrupted):
            scheduler.run_once()
    assert _view(service)["state"] == "launching" and not _runs(service)
    clock[0] = due + 10 * MINUTE
    if not authorized:
        service.digital_profile = None
        assert ScheduledOwnerWork(service).run_once() == "blocked"
        assert not _runs(service) and _view(service)["state"] == "blocked"
        return
    assert ScheduledOwnerWork(service).run_once() == "skipped"
    saved = _view(service)
    assert saved["run_at"] == utc(clock[0]) and saved["watch"]["status"] == "armed"
    assert not _runs(service)
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    assert len(source.observed) == 2 and len(_runs(service)) == 1


def test_recovered_committed_admission_keeps_its_identity_budget_and_following_slots(database, monkeypatch):
    service, turn, clock = configured(database, "catchup-committed")
    due = clock[0] + MINUTE
    _schedule(service, turn, due)
    clock[0] = due + MINUTE
    transition = scheduled_work.transition_timeline_thread

    def stop_after_commit(*args, **kwargs):
        if kwargs["event_type"] == "SCHEDULED_WORK_ADMITTED":
            raise RuntimeError("interrupted dispatch")
        return transition(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(scheduled_work, "transition_timeline_thread", stop_after_commit)
        with pytest.raises(RuntimeError, match="interrupted dispatch"):
            ScheduledOwnerWork(service).run_once()
    original, = _runs(service)
    call = _start(service, clock, original.spec.work_id)
    _succeed(service, call, clock, "Prior outcome confirmed.")
    clock[0] = due + 21 * MINUTE
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    recovered, = _runs(service)
    assert recovered.spec == original.spec
    assert _view(service)["run_at"] == utc(due + 10 * MINUTE)
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    assert ScheduledOwnerWork(service).run_once() == "idle"
    assert len(_runs(service)) == 2
    latest = _view(service)
    assert latest["catch_up"]["due_count"] == 2 and latest["catch_up"]["expired_count"] == 1
    assert latest["run_at"] == utc(due + 30 * MINUTE)
    fresh = service.store.load(latest["work_id"], **service._owner)
    assert "Prior outcome confirmed." in fresh.spec.task


def test_skip_retains_the_previous_job_for_the_next_valid_round(database):
    service, turn, clock = configured(database, "catchup-continue")
    due = clock[0] + MINUTE
    _schedule(service, turn, due)
    clock[0] = due
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    first = _start(service, clock, _view(service)["work_id"])
    _succeed(service, first, clock, "Processed item 49")
    clock[0] = due + 15 * MINUTE
    assert ScheduledOwnerWork(service).run_once() == "skipped"
    assert _view(service)["work_id"] == first.work_id and len(_runs(service)) == 1
    clock[0] = due + 20 * MINUTE
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    current = _view(service)
    assert "catch_up" not in current
    fresh = service.store.load(current["work_id"], **service._owner)
    assert "Processed item 49" in fresh.spec.task and len(_runs(service)) == 2


def test_receipt_requires_a_full_missed_minute_and_annotation_respects_bytes_and_marker():
    native = engine()
    due = parse_utc_timestamp("2026-03-28T07:00:00Z")
    rule = {"repeat_minutes": 10}
    assert native.schedule_receipt(due, {}, due + MINUTE) == {}
    assert native.schedule_receipt(due, rule, due + MINUTE - timedelta(microseconds=1)) == {}
    saved = native.schedule_receipt(due, rule, due + MINUTE)
    assert saved == {"catch_up": native.schedule_window(due, rule, due + MINUTE)}
    marker = "[private]"
    assert native.schedule_annotate(marker, saved, marker) == marker
    suffix = native.schedule_annotate("", saved, marker)
    assert "het moment van " + utc(due) in suffix
    task = "é" + "x" * (16_382 - len(suffix.encode()))
    assert native.schedule_annotate(task, saved, marker) == task + suffix
    assert native.schedule_annotate(task + "x", saved, marker) == task + "x"


def test_native_window_keeps_microsecond_grace_and_original_reservation():
    due = parse_utc_timestamp("2026-03-28T07:00:00Z")
    next_day = parse_utc_timestamp("2026-03-29T06:00:00Z")
    calendar = {"repeat_minutes": {"daily_at": "08:00", "timezone": "Europe/Amsterdam", "grace_minutes": 5}}
    interval = {"repeat_minutes": 1380, "grace_minutes": 5}
    assert engine().SCHEDULING_VERSION == 1
    for request in (calendar, interval):
        boundary = next_day + 5 * MINUTE
        assert engine().schedule_expired(due, request, boundary, boundary) is None
        late = boundary + timedelta(microseconds=1)
        assert engine().schedule_expired(due, request, boundary, late) == {
            "from_utc": utc(due), "latest_utc": utc(next_day), "expired_count": 2,
            "due_count": 2, "decision": "skipped",
        }
        assert engine().schedule_window(due, request, late)["expired_count"] == 2
        frozen = engine().schedule_expired(due, request, due, next_day)
        assert frozen["latest_utc"] == utc(due) and frozen["due_count"] == 1
