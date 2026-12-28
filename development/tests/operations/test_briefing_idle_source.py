"""Measure home-state reads on actual personal briefing ticks."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

import pytest
from eva.operations.mcp_plugins import scheduled_automations as scheduler
from eva.operations.personal_briefing_daemon import PersonalBriefingService

from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

from eva.operations import personal_briefing_daemon as briefing


def test_briefing_ticks_read_home_states_only_when_needed(tmp_path, monkeypatch):
    queries = []
    sends = []
    raw = json.dumps([
        {"entity_id": "zone.home", "state": "0", "attributes": {"friendly_name": "Testplaats"}},
        {"entity_id": "weather.fixture", "state": "bewolkt", "attributes": {"temperature": 8.5}},
    ]).encode()

    class HomeAssistant(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            queries.append(self.path)
            assert self.path == "/api/states"
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    def no_public_api(_url):
        raise AssertionError("This test uses only its local Home Assistant fixture")

    monkeypatch.setenv("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "10001")
    with ThreadingHTTPServer(("127.0.0.1", 0), HomeAssistant) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setattr(briefing, "resolve_runtime_ha_credentials",
            lambda _path: (f"http://127.0.0.1:{server.server_port}", "fixture"))
        svc = briefing.PersonalBriefingService(tmp_path,
            route_provider=briefing.TravelRouteProvider(tmp_path, http_get_json=no_public_api),
            telegram_sender=lambda chat, text: (sends.append((chat, text)) or True))
        for member in briefing.HouseholdHeadSettings(svc.mp_dir).status()["members"]:
            svc.update_member_preferences(member["member_id"], pre_departure_enabled=False)
        svc.update_member_preferences("owner-jaap", morning_time="08:15")

        counts = []

        def tick(minute):
            queries.clear()
            result = svc.run_due_checks(now=datetime(2026, 12, 8, 7, minute, tzinfo=UTC))
            counts.append(len(queries))
            return result

        try:
            assert tick(0) == []
            due = tick(15)
            assert [(item["kind"], item["telegram"]) for item in due] == [("dagoverzicht", True)]
            assert len(sends) == 1 and sends[0][0] == "10001" and "8.5°C" in sends[0][1]
            assert tick(16) == [] and len(sends) == 1
            svc.update_member_preferences("owner-jaap", pre_departure_enabled=True)
            assert tick(17) == [] and len(sends) == 1
            print("HA GETs (idle, due, already sent, departure enabled):", counts)
            assert counts == [0, 1, 0, 1]
        finally:
            server.shutdown()
            worker.join(3)


class Hub(scheduler.ScheduledAutomationsMixin):
    def __init__(self, path, execute):
        self.runtime_root = path
        self.automations_file = path / "scheduled-automations.json"
        self._lock = Lock()
        self._execute_automation_item = execute

    def plan(self, aid="test", when="07:30", **extra):
        return self.handle_scheduled_automations_tool(dict(
            actie="plan", automation_id=aid, soort="capability", doel="fixture",
            dagelijks_om=when, **extra,
        ))

    def act(self, action, aid="test"):
        return self.handle_scheduled_automations_tool(dict(actie=action, automation_id=aid))


@pytest.fixture
def case(tmp_path, monkeypatch):
    clock = ["2026-01-03T06:00:00Z"]
    monkeypatch.setattr(scheduler, "utc_now_iso", lambda: clock[0])
    monkeypatch.setattr(PersonalBriefingService, "run_due_checks", lambda *a, **k: [])
    calls = []

    def execute(item):
        calls.append(item["automation_id"])
        return {"ok": True, "summary_nl": "klaar"}

    return clock, calls, Hub(tmp_path, execute), Hub(tmp_path, execute)


def test_all_24_tasks_survive_jitter_and_capacity_overflow(case):
    clock, calls, a, b = case
    for i in range(24):
        assert a.plan(f"task{i}")["ok"]
    assert not b.plan("extra")["ok"]
    assert b.plan("task0")["ok"]  # Updating an existing plan is still allowed.
    for minute in range(31, 37):
        clock[0] = f"2026-01-03T06:{minute}:03Z"
        assert len(a.run_due_scheduled_automations()) == 4
    assert len(set(calls)) == len(calls) == 24
    assert not b.run_due_scheduled_automations()
    assert all(r["last_run_slot"] == "2026-01-03T07:30" for r in b.list_scheduled_automations())


@pytest.mark.parametrize("when", ["25:00", "07:30, 12:99", "01:00 02:00 03:00 04:00 05:00 06:00 07:00"])
def test_invalid_schedule_never_replaces_existing_plan(case, when):
    _, _, a, b = case
    before = a.plan()["automation"]
    assert not a.plan(when=when)["ok"]
    assert b.list_scheduled_automations() == [before]


def test_daily_catchup_uses_newest_slot_without_replaying_paused_or_stale_work(case):
    clock, calls, a, b = case
    a.plan("fresh", "07:30 07:31")
    a.plan("stale", "07:26")
    a.plan("paused")
    a.act("pauzeer", "paused")
    clock[0] = "2026-01-03T06:33:00Z"
    b.act("hervat", "paused")
    b.plan("new")
    assert len(b.run_due_scheduled_automations()) == 1
    assert calls == ["fresh"] and not a.run_due_scheduled_automations()
    fresh = next(r for r in a.list_scheduled_automations() if r["automation_id"] == "fresh")
    assert fresh["last_run_slot"] == "2026-01-03T07:31"


@pytest.mark.parametrize("interval", [False, True])
def test_two_hubs_that_saw_the_same_due_item_execute_once(case, interval):
    clock, calls, a, b = case
    a.plan(when="" if interval else "07:30", interval_minuten=5 if interval else 0)
    clock[0] = "2026-01-03T06:30:00Z"
    barrier = Barrier(2)

    def poll(hub):
        read = hub.list_scheduled_automations

        def synchronized():
            rows = read()
            barrier.wait(timeout=5)
            return rows

        hub.list_scheduled_automations = synchronized
        return hub.run_due_scheduled_automations()

    with ThreadPoolExecutor(2) as pool:
        assert sum(len(items) for items in pool.map(poll, [a, b])) == 1
    assert calls == ["test"]


def test_crash_after_effect_never_replays_same_slot(case):
    clock, calls, a, b = case
    a.plan()
    clock[0] = "2026-01-03T06:30:00Z"

    def interrupted(item):
        calls.append(item["automation_id"])
        raise SystemExit

    a._execute_automation_item = interrupted
    with pytest.raises(SystemExit):
        a.run_due_scheduled_automations()
    assert not b.run_due_scheduled_automations()
    stored, = b.list_scheduled_automations()
    assert stored["last_ok"] is None and "niet bevestigd" in stored["last_summary"]
    clock[0] = "2026-01-04T06:30:00Z"
    assert len(b.run_due_scheduled_automations()) == 1
    assert calls == ["test", "test"]


def test_effect_can_pause_next_item_and_replace_self_without_stale_write(case):
    clock, _, a, b = case
    a.plan("next")
    a.plan()
    clock[0] = "2026-01-03T06:30:00Z"

    def edit(item):
        assert b.act("pauzeer", "next")["ok"]
        assert b.plan(when="18:00")["ok"]
        return {"ok": True, "summary_nl": "old result"}

    a._execute_automation_item = edit
    assert len(a.run_due_scheduled_automations()) == 1
    current, paused = b.list_scheduled_automations()
    assert not paused["enabled"] and not paused["last_run_slot"]
    assert current["dagelijks_om"] == ["18:00"] and current["last_summary"] == ""


def test_clock_change_does_not_invent_or_repeat_a_daily_time(case):
    clock, calls, a, b = case
    a.plan(when="02:30")
    clock[0] = "2026-03-29T01:03:00Z"
    assert not a.run_due_scheduled_automations()
    clock[0] = "2026-10-25T00:31:00Z"
    assert len(b.run_due_scheduled_automations()) == 1
    clock[0] = "2026-10-25T01:30:00Z"
    assert not a.run_due_scheduled_automations()
    assert calls == ["test"]


def test_manual_run_resets_interval_and_publishes_actual_task_receipt(case, monkeypatch):
    from eva.operations import personal_briefing_daemon as briefing

    clock, _, a, b = case
    records = []
    notices = []
    monkeypatch.setattr(briefing, "deliver_scheduled_automation_outcome",
                        lambda root, **kwargs: notices.append(kwargs["summary_nl"]))
    for hub in (a, b):
        hub._execute_automation_item = scheduler.ScheduledAutomationsMixin._execute_automation_item.__get__(hub)
        hub.start_task_entry = lambda **kwargs: "task-id"
        hub.handle_capability_tool = lambda call: {"ok": True, "stdout": "result"}
        hub.finish_task_entry = lambda task, **result: records.append((task, result))
    assert a.plan(when="", interval_minuten=5)["ok"]
    assert a.act("nu_uitvoeren")["ok"]
    clock[0] = "2026-01-03T06:04:59Z"
    assert not b.run_due_scheduled_automations()
    clock[0] = "2026-01-03T06:05:00Z"
    assert len(b.run_due_scheduled_automations()) == 1
    assert not a.run_due_scheduled_automations()
    assert notices == ["result", "result"]
    assert records == [("task-id", {"status": "completed", "outcome": "result"})] * 2
    stored, = a.list_scheduled_automations()
    assert stored["last_ok"] is True and stored["last_summary"] == "result"


def test_failed_claim_write_never_starts_an_action(case, monkeypatch):
    clock, calls, a, b = case
    assert a.plan()["ok"]
    clock[0] = "2026-01-03T06:30:00Z"

    def unavailable(*args):
        raise OSError("read only")

    monkeypatch.setattr(a, "_save_automations_unlocked", unavailable)
    with pytest.raises(OSError):
        a.run_due_scheduled_automations()
    assert not calls
    assert len(b.run_due_scheduled_automations()) == 1


def test_repeated_plan_is_read_only_even_when_paused_and_edit_keeps_today_consumed(case):
    clock, calls, a, b = case
    clock[0] = "2026-01-03T06:30:01Z"
    assert a.plan()["ok"]
    assert len(a.run_due_scheduled_automations()) == 1
    before = a.automations_file.read_bytes()
    assert "ongewijzigd" in b.plan()["summary_nl"]
    assert b.automations_file.read_bytes() == before
    assert not b.run_due_scheduled_automations()
    assert b.act("pauzeer")["ok"]
    assert not a.plan()["automation"]["enabled"]
    assert b.act("hervat")["ok"]
    assert a.plan(when="07:30 17:00")["automation"]["last_run_slot"] == "2026-01-03T07:30"
    assert not b.run_due_scheduled_automations()
    clock[0] = "2026-01-03T16:00:01Z"
    assert len(b.run_due_scheduled_automations()) == 1 and calls == ["test", "test"]


def test_manual_and_clock_runs_cannot_replace_active_claim_even_on_next_day(case):
    clock, calls, a, b = case
    clock[0] = "2026-01-03T06:30:01Z"
    a.plan()

    def while_running(item):
        assert b.plan()["automation"]["run_id"] == item["run_id"]
        assert not b.act("nu_uitvoeren")["ok"]
        clock[0] = "2026-01-04T06:30:01Z"
        assert not b.run_due_scheduled_automations()
        assert b.list_scheduled_automations()[0]["run_id"] == item["run_id"]
        assert b.plan(when="07:30 17:00")["ok"]
        assert not b.act("nu_uitvoeren")["ok"]
        assert not b.run_due_scheduled_automations()
        return {"ok": True, "summary_nl": "old result"}

    a._execute_automation_item = while_running
    assert len(a.run_due_scheduled_automations()) == 1 and not calls
    assert b.list_scheduled_automations()[0]["last_summary"] == ""
    assert len(b.run_due_scheduled_automations()) == 1 and calls == ["test"]


@pytest.mark.parametrize("bad", [
    b"{", b"[]", b"{}", b'{"contract":"future","automations":[]}',
    b'{"contract":"EvaScheduledAutomations/v1","automations":[{}]}',
    b'{"contract":"EvaScheduledAutomations/v1","automations":[{"automation_id":"../bad"}]}',
])
def test_corrupt_storage_is_never_replaced_by_a_new_plan(case, bad):
    _, calls, a, b = case
    a.automations_file.write_bytes(bad)
    assert not b.plan()["ok"] and not b.act("nu_uitvoeren")["ok"]
    assert not b.act("overzicht")["ok"]
    assert a.list_scheduled_automations() == [] and not a.run_due_scheduled_automations()
    assert not calls and a.automations_file.read_bytes() == bad


def test_other_process_owns_execution_until_abrupt_exit(case):
    import subprocess
    import sys

    clock, calls, a, b = case
    a.plan()
    clock[0] = "2026-01-03T06:30:01Z"
    code = """
import os, sys
from pathlib import Path
from eva.operations.mcp_plugins.scheduled_automation_store import execution_lock
with execution_lock(Path(sys.argv[1]), "test"):
    print("locked", flush=True)
    sys.stdin.readline()
    os._exit(0)
"""
    with subprocess.Popen([sys.executable, "-c", code, str(a.automations_file)],
                          text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
        try:
            assert worker.stdout is not None
            assert worker.stdout.readline().strip() == "locked"
            assert not b.act("nu_uitvoeren")["ok"] and not b.run_due_scheduled_automations()
        finally:
            worker.communicate(input="done", timeout=10)
        assert worker.returncode == 0
    assert len(b.run_due_scheduled_automations()) == 1 and calls == ["test"]


@pytest.mark.parametrize("bad", [{"enabled": "false"}, {"last_run_at": "bad"},
                                 {"dagelijks_om": 42}, {"interval_minuten": True}])
def test_invalid_record_never_triggers_an_effect(case, bad):
    import json
    clock, calls, a, b = case
    assert a.plan(when="", interval_minuten=5)["ok"]
    data = json.loads(a.automations_file.read_bytes())
    data["automations"][0].update(bad)
    a.automations_file.write_text(json.dumps(data))
    assert not b.run_due_scheduled_automations() and not calls
    assert not b.plan()["ok"]
    assert json.loads(a.automations_file.read_bytes()) == data


def test_edit_stays_paused_until_explicit_resume(case):
    clock, calls, a, b = case
    a.plan()
    assert a.act("pauzeer")["ok"]
    assert b.plan(when="08:00")["automation"]["enabled"] is False
    clock[0] = "2026-01-03T07:00:00Z"
    assert not a.run_due_scheduled_automations() and not calls


def test_daily_times_normalize_deduplicate_and_preserve_clock_grammar():
    parse = scheduler.ScheduledAutomationsMixin._parse_daily_times
    assert parse("23:59; 7:05,07:05\n00:00 7:0５") == ["00:00", "07:05", "23:59"]
    assert parse("7:05, 24:00") == []
    assert parse("2２:15") == []
    assert parse("01:00 02:00 03:00 04:00 05:00 06:00 6:00")[-1] == "06:00"
