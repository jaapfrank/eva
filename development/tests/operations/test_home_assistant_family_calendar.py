from __future__ import annotations

from datetime import datetime
import json
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from eva.adapters.connectors.home_assistant_family_calendar import (
    FAMILY_CALENDAR_ENV,
    configured_family_calendar_entity,
    read_family_calendar,
)


NOW = datetime(2026, 12, 4, 17, tzinfo=ZoneInfo("Europe/Amsterdam"))


def test_family_calendar_is_only_explicitly_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FAMILY_CALENDAR_ENV, raising=False)
    assert configured_family_calendar_entity() is None
    monkeypatch.setenv(FAMILY_CALENDAR_ENV, "calendar.family_events")
    assert configured_family_calendar_entity() == "calendar.family_events"
    for invalid in ("calendar.family/../private", "calendar.family?x=1", "*", "person.family", "calendar.a,calendar.b"):
        assert configured_family_calendar_entity(invalid) is None
        def not_allowed(*_args: object) -> tuple[int, bytes]:
            pytest.fail("An unconfigured or invalid entity must not contact Home Assistant")
        result = read_family_calendar(not_allowed, entity_id=invalid, now=NOW)
        assert not result["ok"] and result["reason"] == "family_calendar_not_configured"


def test_family_calendar_queries_one_calendar_and_returns_next_without_private_fields() -> None:
    def request(method: str, url: str, timeout: float) -> tuple[int, bytes]:
        assert method == "GET"
        assert 0 < timeout <= 2.0
        target = urlsplit(url)
        assert target.path == "/api/calendars/calendar.shared"
        assert parse_qs(target.query) == {
            "start": ["2026-12-04T17:00:00+01:00"],
            "end": ["2026-12-05T17:00:00+01:00"],
        }
        rows = [
            {"summary": "All day tomorrow", "start": {"date": "2026-12-05"}, "end": {"date": "2026-12-06"}},
            {"summary": "Not upcoming", "start": {"date": "2026-12-04"}, "end": {"date": "2026-12-05"}},
            {"summary": "Family\nmeeting", "start": {"dateTime": "2026-12-04T17:59:00Z"},
             "end": {"dateTime": "2026-12-04T18:59:00Z"}, "description": "Never expose", "location": "Never expose"},
            {"summary": "Out of window", "start": {"date": "2026-12-06"}, "end": {"date": "2026-12-07"}},
        ]
        return 200, json.dumps(rows).encode()

    result = read_family_calendar(request, entity_id="calendar.shared", now=NOW, days=1, limit=2)
    assert result == {"ok": True, "events": [
        {"summary": "Family meeting", "start_iso": "2026-12-04T18:59:00+01:00",
         "end_iso": "2026-12-04T19:59:00+01:00", "all_day": False},
        {"summary": "All day tomorrow", "start_iso": "2026-12-05",
         "end_iso": "2026-12-06", "all_day": True},
    ]}


@pytest.mark.parametrize(("status", "data", "reason"), [
    (401, b"[]", "family_calendar_unavailable"),
    (403, b"[]", "family_calendar_unavailable"),
    (404, b"[]", "family_calendar_unavailable"),
    (200, b"", "family_calendar_invalid_response"),
    (200, b"{}", "family_calendar_invalid_response"),
    (200, b'[{"start":{"dateTime":"2026-12-05T09:00:00"}}]', "family_calendar_invalid_response"),
])
def test_family_calendar_transport_and_payload_failure_is_not_empty(status: int, data: bytes, reason: str) -> None:
    result = read_family_calendar(lambda *_: (status, data), entity_id="calendar.shared", now=NOW)
    assert result == {"ok": False, "reason": reason, "events": []}


def test_family_calendar_successful_empty_window_is_an_empty_calendar() -> None:
    result = read_family_calendar(lambda *_: (200, b"[]"), entity_id="calendar.shared", now=NOW)
    assert result == {"ok": True, "events": []}


def test_local_day_includes_all_day_and_overlapping_events():
    from datetime import date
    from zoneinfo import ZoneInfo
    from urllib.parse import parse_qs, urlsplit

    zone = ZoneInfo("Europe/Amsterdam")
    now = datetime(2026, 12, 4, 15, 0, tzinfo=zone)
    day = date(2026, 12, 4)
    fixtures = [
        {"summary": "All day", "start": {"date": "2026-12-04"}, "end": {"date": "2026-12-05"}},
        {"summary": "In progress", "start": {"dateTime": "2026-12-04T14:00:00+01:00"},
         "end": {"dateTime": "2026-12-04T16:00:00+01:00"}},
        {"summary": "At midnight next day", "start": {"date": "2026-12-05"}, "end": {"date": "2026-12-06"}},
        {"summary": "Ends at the day boundary", "start": {"date": "2026-12-03"}, "end": {"date": "2026-12-04"}},
    ]

    def source(method: str, path: str, timeout: float) -> tuple[int, bytes]:
        assert parse_qs(urlsplit(path).query) == {
            "start": ["2026-12-04T00:00:00+01:00"], "end": ["2026-12-05T00:00:00+01:00"]}
        return 200, json.dumps(fixtures).encode()

    output = read_family_calendar(source, entity_id="calendar.shared", now=now, local_day=day, limit=5)
    assert [event["summary"] for event in output["events"]] == ["All day", "In progress"]
    assert output["truncated"] is False
