"""Long-range calendar checks use an offline inventory and a private owner turn."""
from dataclasses import replace
from datetime import date, datetime
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from eva.adapters.connectors.home_assistant_family_calendar import FAMILY_CALENDAR_ENV, read_family_calendar
from eva.application.action_rejection import human_rejection
from eva.application.conversation import ConversationActionCall, ConversationActionInputRejected, ConversationConflict
from eva.providers import smart_home_fast_actions as smart
from tests.application.test_calendar_range import calendars, event  # noqa: F401


WINDOW = "2027-02-01/2028-08-31"


@pytest.fixture
def owner(calendars, monkeypatch):
    monkeypatch.setenv(FAMILY_CALENDAR_ENV, "calendar.red")
    calendars.turn = replace(calendars.turn, occurred_at="2026-12-18T12:00:00Z")
    calendars.inventory.append({"entity_id": "calendar.other", "name": "Other"})
    return calendars


def test_single_family_calendar_supports_long_window_and_title_filter_before_limit(owner):
    c = owner
    rows = [event("Ordinary", "2027-02-01", "2027-02-02")] * 18
    rows[0]["description"] = "Vakantie"
    c.events["calendar.red"] = rows + [
        event("Zomervakantie", "2028-08-31", "2028-09-02"),
        event("Wintervakantie", "2027-01-30", "2027-02-02"),
        event("Later vakantie", "2028-09-01", "2028-09-02"),
    ]
    out = c.read(WINDOW, at=c.turn, target="family_calendar", calendar_query="VAKANTIE")
    assert out["ok"] and not out["truncated"]
    assert c.calls == [
        ("/api/calendars", {}),
        ("/api/calendars/calendar.red", {
            "start": ["2027-02-01T00:00:00+01:00"], "end": ["2028-09-01T00:00:00+02:00"]}),
    ]
    assert [ev["summary"] for ev in out["events"]] == ["Wintervakantie", "Zomervakantie"]
    assert "private-" not in json.dumps(out)
    assert c.read("2030-12-31", at=c.turn, target="Rood")["local_date"] == "2030-12-31"
    out = c.read(WINDOW, at=c.turn, target="Rood")
    assert out["truncated"] and len(out["events"]) == 15 and not out["ok"]


def test_large_window_requires_a_specific_calendar_before_any_io(owner):
    for target in (None, "alles", " "):
        with pytest.raises(ConversationActionInputRejected) as exc:
            owner.read(WINDOW, at=owner.turn, target=target)
        error = exc.value
        assert error.fields == ("target",) and "family_calendar" in error.prompt
        call = ConversationActionCall("id", smart.SMART_HOME_LIVE.name, {"operation": "read_calendars"})
        assert "Welke agenda" in human_rejection(call, error.fields, error.prompt, [])
    assert not owner.calls


@pytest.mark.parametrize("label", ["2026-11-16", "2031-12-19", "2027-01-01/2029-01-01"])
def test_owner_bounds_are_enforced_before_inventory(owner, label):
    with pytest.raises(ConversationActionInputRejected):
        owner.read(label, at=owner.turn, target="Rood")
    assert not owner.calls


def test_shared_clients_and_unverified_speakers_cannot_search_private_windows(owner):
    for kind, person in (("household", "owner"), ("private_person", "visitor")):
        caller = SimpleNamespace(principal_id=person, conversation_id="household:test", project_id=None,
                                 audience=SimpleNamespace(kind=kind, principal_id=person))
        with pytest.raises(ConversationConflict):
            owner.read(WINDOW, at=caller, target="family_calendar")
    with pytest.raises(ConversationConflict):
        owner.read(WINDOW, at=replace(owner.turn, conversation_id="household:guest:test"), target="Rood")
    with pytest.raises(ConversationActionInputRejected):
        owner.read("2028-01-01", at=owner.turn, operation="read_family_calendar")
    with pytest.raises(ValueError):
        read_family_calendar(lambda *_: pytest.fail("No shared lookup"), entity_id="calendar.red",
                             now=datetime(2026, 12, 18, tzinfo=ZoneInfo("Europe/Amsterdam")),
                             local_day=date(2028, 1, 1), overview=True)
    assert not owner.calls


def test_end_date_without_start_fails_before_request():
    with pytest.raises(ValueError, match="Invalid calendar dates"):
        read_family_calendar(lambda *_: pytest.fail("No network request without a start date"),
                             entity_id="calendar.red", now=datetime(2026, 12, 18, tzinfo=ZoneInfo("Europe/Amsterdam")),
                             local_end_day=date(2026, 12, 22), overview=True, targeted_owner=True)


def test_no_fallback_to_an_unrelated_alias_or_ambiguous_source(owner, monkeypatch):
    owner.inventory.append({"entity_id": "calendar.decoy", "name": "family_calendar"})
    monkeypatch.delenv(FAMILY_CALENDAR_ENV)
    assert owner.read(WINDOW, at=owner.turn, target="family_calendar")["reason"] == "unknown_target"
    owner.inventory.append({"entity_id": "calendar.same", "name": "Rood"})
    assert owner.read(WINDOW, at=owner.turn, target="Rood")["reason"] == "ambiguous_target"
    assert owner.calls == [("/api/calendars", {})] * 2


@pytest.mark.parametrize("overflow", ["bytes", "rows", "unavailable"])
def test_dense_window_split_preserves_local_midnights_and_no_duplicate_overlap(owner, monkeypatch, overflow):
    original = smart.ha_http_request
    pages = []
    def source(origin, token, method, path, **kwargs):
        parsed = urlsplit(path)
        if parsed.path == "/api/calendars":
            return original(origin, token, method, path, **kwargs)
        assert method == "GET" and parsed.path == "/api/calendars/calendar.red"
        assert kwargs["max_bytes"] == 256 * 1024 + 1
        params = parse_qs(parsed.query)
        pages.append((params["start"][0], params["end"][0]))
        if len(pages) == 1:
            raw = b"x" * (256 * 1024 + 1) if overflow == "bytes" else json.dumps([{}] * 251).encode()
            return 200, {}, raw
        if overflow == "unavailable" and len(pages) == 3:
            return 503, {}, b""
        return 200, {}, json.dumps([event("Camp", "2027-03-20", "2027-04-04"),
                                     event("Museum", "2027-04-01", "2027-04-02")]).encode()

    monkeypatch.setattr(smart, "ha_http_request", source)
    out = owner.read("2027-03-01/2027-05-01", at=owner.turn, target="Rood")
    assert len(pages) == 3 and pages[1][1] == pages[2][0] == "2027-04-01T00:00:00+02:00"
    assert pages[1][0] == "2027-03-01T00:00:00+01:00"
    if overflow == "unavailable":
        assert not out["ok"] and out["status"] == "unavailable"
    else:
        assert out["ok"] and [ev["summary"] for ev in out["events"]] == ["Camp", "Museum"]
