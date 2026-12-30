"""Calendar selection must not infer a person's identity from a partial name."""
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application.task_runtime import engine
from eva.operations import personal_briefing_daemon as briefing


MEMBER = {"role": "gezin", "member_id": "id-a", "principal_id": "pid-a",
          "display_name": "Ann", "status": "active"}


@pytest.mark.parametrize("personal", [True, False])
def test_duplicate_display_names_keep_exact_member_and_principal_bindings(personal):
    native = engine()
    services = {
        label: {"service_kind": "calendar", **fields} for label, fields in [
            ("name", {"for_person": "Ann"}),
            ("id", {"member_id": "id-a"}),
            ("principal", {"principal_id": "pid-a"}),
            ("wrong_id", {"member_id": "ann"}),
            ("conflict", {"member_id": "id-a", "principal_id": "pid-b"}),
        ]
    }
    assert native.household_brief_sources(MEMBER, services, personal, False) == ("", ["id", "principal"])
    wall = {"members": [{"id": "id-a", "name": "Ann", "calendar_entity": "calendar.a"},
                        {"id": "id-b", "name": " ANN ", "calendar_entity": "calendar.b"}],
            "custom_events": [{"member_id": key, "date": "2026-12-30"} for key in ("id-a", "id-b", "ann")]}
    display, events = native.household_brief_wall(
        MEMBER, wall, "ann", personal, False, "2026-12-30", "2026-12-30")
    assert display == ""
    assert events == [wall["custom_events"][0]]
    assert native.household_brief_entities(wall, "calendar.family", [], display, False, "id-a") == [
        "calendar.family", "calendar.a"]


def test_ha_fallback_uses_complete_calendar_slug():
    states = [{"entity_id": "calendar." + slug} for slug in
              ("joann", "anna", "ann_private", "family_work", "gezinslid", "ann", "family")]
    assert engine().household_brief_entities({}, None, states, "ann", False) == [
        "calendar.ann", "calendar.family"]


def test_briefing_rejects_ambiguous_names_before_contacting_services(tmp_path, monkeypatch):
    roster = [MEMBER, dict(MEMBER, member_id="id-b", principal_id="pid-b", display_name=" ANN ")]
    monkeypatch.setattr(briefing, "HouseholdHeadSettings", lambda root: SimpleNamespace(
        status=lambda **kw: {"members": roster}))
    calls = []
    hub = SimpleNamespace(
        wall_dashboard=SimpleNamespace(load=lambda: {}),
        _load_services_map=lambda: {"ambiguous": {"service_kind": "calendar", "for_person": "ann"},
                                    "own": {"service_kind": "calendar", "member_id": "id-a"}},
        execute_service=lambda name, *args: calls.append(name) or {"events": []})
    routes = Mock(fetch_weather_for_location=lambda *args, **kwargs: {})
    service = briefing.PersonalBriefingService(tmp_path, hub=hub, route_provider=routes, ha_states_fetcher=list)
    monkeypatch.setattr(service, "_ha_calendar_req", lambda: None)
    result = service.build_and_deliver_briefing(caller_role="gezin", caller_member_id="id-a",
        now=datetime(2026, 12, 30, 12, tzinfo=UTC), deliver_telegram=False)
    assert result["ok"] and calls == ["own"]


@pytest.mark.parametrize("duplicate_id", [False, True])
def test_own_wall_id_precludes_a_second_calendar_even_if_the_name_changed(duplicate_id):
    wall = {"members": [{"id": "id-a", "name": "Tess", "calendar_entity": "calendar.a"},
                        {"id": "id-b", "name": "Ann", "calendar_entity": "calendar.b"}],
            "custom_events": [{"member_id": key, "date": "2026-12-30"} for key in ("id-a", "id-b", "ann")]}
    if duplicate_id:
        wall["members"].append({"id": "id-a", "name": "Third", "calendar_entity": "calendar.c"})
    native = engine()
    display, events = native.household_brief_wall(
        MEMBER, wall, "ann", False, False, "2026-12-30", "2026-12-30")
    assert display == ""
    assert events == ([] if duplicate_id else [wall["custom_events"][0]])
    fallback = [{"entity_id": "calendar.ann"}]
    assert native.household_brief_entities(wall, None, fallback, "ann", False, "id-a") == (
        [] if duplicate_id else ["calendar.a"])


def _vault_events(tmp_path, zone, events):
    from zoneinfo import ZoneInfo
    hub = SimpleNamespace(
        _load_services_map=lambda: {"own": {"service_kind": "calendar", "member_id": "id-a"}},
        execute_service=lambda *args: {"events": events})
    service = briefing.PersonalBriefingService(tmp_path, hub=hub)
    return service.collect_member_events(dict(MEMBER, role="familie_extern"),
        now_local=datetime(2026, 12, 14, tzinfo=ZoneInfo(zone)))


def test_timed_vault_event_is_selected_by_local_day_but_all_day_does_not_move(tmp_path):
    events = _vault_events(tmp_path, "Asia/Tokyo", [
        {"summary": "Later", "start_iso": "2026-12-15T00:10:00+09:00", "location": "B"},
        {"summary": "First", "start_iso": "2026-12-14T15:05:00Z", "end_iso": "2026-12-14T15:55:00Z",
         "date": "2026-12-14", "start_time": "15:05", "location": "A"},
        {"summary": "Birthday", "start_iso": "2026-12-14", "all_day": True},
    ])
    assert [row["summary"] for row in events] == ["Birthday", "First", "Later"]
    assert events[0]["date"] == "2026-12-14" and events[0]["all_day"]
    first = engine().household_brief_first(events, "dagoverzicht", "2026-12-15", "2026-12-16")
    assert first["start_iso"] == "2026-12-15T00:05:00+09:00"
    assert first["start_time"] == "00:05" and first["end_time"] == "00:55"


def test_repeated_hour_requires_and_preserves_a_provider_offset(tmp_path):
    events = _vault_events(tmp_path, "Europe/Amsterdam", [
        {"summary": "Clock", "start_iso": "2026-10-25T01:30:00Z"},
        {"summary": "Clock", "start_iso": "2026-10-25T00:30:00Z"},
        {"summary": "Clock", "start_iso": "2026-10-25T02:30:00+02:00"},
        {"summary": "Ambiguous", "start_iso": "2026-10-25T02:30:00"},
    ])
    assert [row["start_iso"] for row in events] == [
        "2026-10-25T02:30:00+02:00", "2026-10-25T02:30:00+01:00"]


@pytest.mark.parametrize("uid", [None, "linked"])
def test_departure_receipt_survives_local_day_conversion(tmp_path, monkeypatch, uid):
    roster = [dict(MEMBER, role="familie_extern", home_location="Home")]
    monkeypatch.setattr(briefing, "HouseholdHeadSettings", lambda root: SimpleNamespace(
        status=lambda **kw: {"members": roster}))
    event = {"uid": uid, "summary": "Route", "start_iso": "2026-12-14T21:05:00Z", "location": "A"}
    hub = SimpleNamespace(
        _load_services_map=lambda: {"own": {"service_kind": "calendar", "member_id": "id-a"}},
        execute_service=lambda *args: {"events": [event]})
    calls = []
    service = briefing.PersonalBriefingService(tmp_path, hub=hub, ha_states_fetcher=list,
        route_provider=Mock(estimate_route=lambda *args, **kw: calls.append(args)))
    legacy_uid = uid or sha256(b"route|2026-12-14T21:05").hexdigest()[:12]
    state = service._load_state_unlocked()
    state["sent_departures"][f"id-a:{legacy_uid}:2026-12-14T21:05"] = "2026-12-15T05:34:00+09:00"
    monkeypatch.setattr(service, "_load_state_unlocked", lambda: state)
    now = datetime(2026, 12, 14, 20, 35, tzinfo=UTC)
    service.run_due_checks(now=now, tz_name="Asia/Tokyo")
    assert not calls
    state["sent_departures"].clear()
    service.run_due_checks(now=now, tz_name="Asia/Tokyo")
    assert calls == [("Home", "A")]
