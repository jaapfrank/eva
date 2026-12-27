"""Private calendar windows against an in-memory Home Assistant fixture only."""
from dataclasses import replace
from hashlib import sha256
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from eva.application.conversation import (
    ConversationActionCall, ConversationActionInputRejected, ConversationConflict, ConversationTurn,
)
from eva.providers import smart_home_fast_actions as smart
from eva.providers.home_assistant import HomeAssistantProviderSettings


@pytest.fixture
def calendars(monkeypatch):
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    inventory = [{"entity_id": "calendar.red", "name": "Rood"}]
    events = {"calendar.red": []}
    calls = []

    def fixture_http(_origin, _token, method, path, **kwargs):
        assert method == "GET"
        parsed = urlsplit(path)
        calls.append((parsed.path, parse_qs(parsed.query)))
        if parsed.path == "/api/calendars":
            return 200, {}, json.dumps(inventory).encode()
        assert parsed.path.startswith("/api/calendars/")
        data = events[parsed.path.split("/")[-1]]
        if isinstance(data, int):
            return data, {}, b""
        return 200, {}, json.dumps(data).encode()

    monkeypatch.setattr(smart, "ha_http_request", fixture_http)
    fast = smart.SmartHomeFastActions(HomeAssistantProviderSettings(
        endpoint_url="http://fixture.invalid", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(sha256(b"owner").hexdigest(),),
        event_domains=("light",), api_enabled=True,
    ))
    turn = ConversationTurn.private("tenant", "fixture", "owner", "dashboard:fixture", "test",
                                    "Welke afspraken heb ik?", "2026-03-19T15:00:00Z")

    def read(label, *, at=turn, **extra):
        args = {"operation": "read_calendars", "calendar_date": label, **extra}
        call = ConversationActionCall("read", smart.SMART_HOME_LIVE.name, args)
        return fast.execute(at, call).output

    return SimpleNamespace(read=read, calls=calls, events=events, inventory=inventory, turn=turn)


def event(title, start, end):
    key = "dateTime" if "T" in start else "date"
    return {"summary": title, "start": {key: start}, "end": {key: end},
            "location": "private-room", "description": "private-note"}


def test_inclusive_week_uses_two_local_midnights_and_overlapping_events(calendars):
    c = calendars
    c.events["calendar.red"] = [
        event("Earlier", "2026-03-22", "2026-03-23"),
        event("Spans midnight", "2026-03-22T22:30:00Z", "2026-03-22T23:30:00Z"),
        event("From Monday", "2026-03-23", "2026-03-24"),
        event("Sunday evening", "2026-03-29T21:59:00Z", "2026-03-29T22:03:00Z"),
        event("Following Monday", "2026-03-29T22:00:00Z", "2026-03-29T22:20:00Z"),
    ]
    out = c.read("2026-03-23/2026-03-29", target="Rood", calendar_limit=15)
    assert c.calls == [
        ("/api/calendars", {}),
        ("/api/calendars/calendar.red", {
            "start": ["2026-03-23T00:00:00+01:00"], "end": ["2026-03-30T00:00:00+02:00"]}),
    ]
    assert out["start_date"] == "2026-03-23" and out["end_date"] == "2026-03-29"
    assert out["timezone"] == "Europe/Amsterdam" and out["operation_kind"] == "read"
    assert out["ok"] and out["status"] == "verified" and out["completeness"] == "complete"
    assert not out["truncated"]
    assert [row["summary"] for row in out["events"]] == ["Spans midnight", "From Monday", "Sunday evening"]
    assert "private-" not in json.dumps(out) and "calendar.red" not in json.dumps(out)


def test_slow_calendars_read_in_parallel_without_crossing_request_boundaries():
    from contextvars import ContextVar
    from threading import Barrier

    from eva.adapters.connectors.home_assistant_family_calendar import read_calendar_batch
    from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope

    caller = ContextVar[str | None]("caller", default=None)
    caller.set("A")
    gate = Barrier(4, timeout=3)
    calls = []

    def read(key):
        assert caller.get() == "A"
        calls.append(key)
        gate.wait()
        return {"source": key}

    sources = [(str(i), f"calendar {i}") for i in range(8)]
    assert read_calendar_batch(sources, read) == [(name, {"source": key}) for key, name in sources]
    signal = CancellationSignal()
    signal.cancel()
    with cancellation_scope(signal), pytest.raises(WorkInterrupted):
        read_calendar_batch(sources, read)
    assert len(calls) == 8


def test_fall_back_preserves_actual_order_across_sources_and_within_one_calendar(calendars):
    c = calendars
    c.inventory.append({"entity_id": "calendar.blue", "name": "Blauw"})
    c.events["calendar.red"] = [
        event("Next", "2026-10-25T01:05:00Z", "2026-10-25T01:35:00Z"),
        event("First", "2026-10-25T00:55:00Z", "2026-10-25T01:03:00Z"),
    ]
    c.events["calendar.blue"] = [event("Between", "2026-10-25T01:02:00Z", "2026-10-25T01:04:00Z")]
    turn = replace(c.turn, occurred_at="2026-10-17T22:59:59Z")
    out = c.read("2026-10-19/2026-10-25", at=turn)
    assert c.calls[1][1] == {"start": ["2026-10-19T00:00:00+02:00"], "end": ["2026-10-26T00:00:00+01:00"]}
    assert [row["summary"] for row in out["events"]] == ["First", "Between", "Next"]
    short = c.read("2026-10-19/2026-10-25", at=turn, calendar_limit=1)
    assert short["events"][0]["summary"] == "First" and short["truncated"]
    assert short["status"] == short["completeness"] == "partial" and not short["ok"]


@pytest.mark.parametrize("label", [None, "2026-03-23", "2026-03-23/2026-03-29"])
def test_one_busy_calendar_cannot_silently_hide_events(calendars, label):
    c = calendars
    c.events["calendar.red"] = [event(str(i), "2026-03-23", "2026-03-24") for i in range(12)]
    out = c.read(label, calendar_limit=12)
    assert len(out["events"]) == 12 and not out["truncated"] and out["ok"]
    if label == "2026-03-23":
        assert out["local_date"] == label
    out = c.read(label, calendar_limit=9)
    assert out["status"] == out["completeness"] == "partial" and not out["ok"]
    assert len(out["events"]) == 9 and out["truncated"]


def test_source_failure_and_response_ceiling_never_mean_a_free_week(calendars):
    c = calendars
    c.events["calendar.red"] = [event("Many", "2026-03-23", "2026-03-24")] * 251
    out = c.read("2026-03-23/2026-03-29")
    assert out["status"] == "partial" and out["truncated"] and not out["ok"]
    c.events["calendar.red"] = [event("x" * (256 * 1024), "2026-03-23", "2026-03-24")]
    out = c.read("2026-03-23/2026-03-29")
    assert out["status"] == "partial" and out["truncated"] and not out["ok"]
    c.events["calendar.red"] = 503
    out = c.read("2026-03-23/2026-03-29")
    assert out["status"] == "unavailable" and not out["ok"]
    c.inventory.append({"entity_id": "calendar.blue", "name": "Blauw"})
    c.events["calendar.blue"] = [event("Music", "2026-03-23", "2026-03-24")]
    out = c.read("2026-03-23/2026-03-29")
    assert out["status"] == "partial" and out["sources_unavailable"] == ["Rood"]
    assert out["events"][0]["summary"] == "Music" and not out["truncated"]


@pytest.mark.parametrize("bad", [
    "2026-03-25/2026-03-24", "2026-03-10/2026-04-10", "2026-03-22/2026-04-20",
    "2026-02-15/2026-03-01", "2026-03-32/2026-04-01", "2026-03-24/", "20260324/20260329",
    "2026-03-24/2026-03-28/2026-03-29", "", False, ["2026-03-23", "2026-03-29"],
])
def test_bad_dates_fail_before_inventory_or_any_external_action(calendars, bad):
    with pytest.raises(ConversationActionInputRejected):
        calendars.read(bad)
    assert not calendars.calls


def test_private_interval_is_not_a_shared_room_capability(calendars):
    turn = calendars.turn
    shared = SimpleNamespace(principal_id="owner", conversation_id="household:test", project_id=None,
                             audience=SimpleNamespace(kind="household", principal_id="owner"))
    with pytest.raises(ConversationConflict):
        calendars.read("2026-03-23/2026-03-29", at=shared)
    with pytest.raises(ConversationActionInputRejected):
        calendars.read("2026-03-23/2026-03-29", at=turn, operation="read_family_calendar")
    assert not calendars.calls


def test_merged_limit_and_source_limit_are_distinct(calendars):
    c = calendars
    for i in range(12):
        c.inventory.append({"entity_id": f"calendar.extra{i}", "name": f"Extra {i}"})
        c.events[f"calendar.extra{i}"] = []
    out = c.read("2026-03-23/2026-03-29")
    assert out["status"] == "partial" and not out["truncated"] and out["sources_not_checked_count"] == 1
    assert len(c.calls) == 13  # inventory plus twelve bounded reads
    c.inventory.pop()
    for i in range(2):
        c.events[f"calendar.extra{i}"] = [event(str(j), "2026-03-23", "2026-03-24") for j in range(8)]
    out = c.read("2026-03-23/2026-03-29")
    assert out["status"] == "partial" and out["truncated"] and out["sources_not_checked_count"] == 0
    assert len(out["events"]) == 15
