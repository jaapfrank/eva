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


def test_selected_source_is_the_same_on_the_board_and_in_household_voice(tmp_path, monkeypatch):
    from eva.operations.appliance_family_calendar_setup import update_family_calendar_env, validate_family_calendar_selection
    from eva.operations.wall_dashboard import WallDashboardStore, build_wall_dashboard_snapshot

    calls = []
    a_calendar = b'[{"summary":"Muziekles","start":{"dateTime":"2026-12-05T16:00:00+01:00"},"end":{"dateTime":"2026-12-05T17:00:00+01:00"}}]'
    board_rows = b'[{"entity_id":"calendar.private","state":"off"},{"entity_id":"calendar.fixture","state":"off"}]'

    def source(method, path, timeout):
        calls.append((method, path.split("?", 1)[0]))
        if path == "/api/states":
            return 200, board_rows
        if path == "/api/states/calendar.fixture":
            return 200, b'{"entity_id":"calendar.fixture","state":"off"}'
        if path.startswith("/api/calendars/calendar.fixture?"):
            return 200, a_calendar
        pytest.fail(f"Not the selected family source: {method} {path}")

    def setup_http(_url, _token, method, path, *, timeout, max_bytes):
        status, data = source(method, path, timeout)
        return status, {}, data

    monkeypatch.setattr("eva.adapters.connectors.home_assistant_service_query.ha_http_request", setup_http)
    chosen = validate_family_calendar_selection(
        {"family_calendar_entity": "calendar.fixture"}, "http://homeassistant.local:8123", "fixture-credential",
    )
    env = {}
    update_family_calendar_env(env, {"family_calendar_entity": chosen})
    monkeypatch.setenv(FAMILY_CALENDAR_ENV, env[FAMILY_CALENDAR_ENV])
    now = datetime.fromisoformat("2026-12-05T11:00:00+01:00")
    board = build_wall_dashboard_snapshot(
        store=WallDashboardStore(tmp_path / "wall.json"), family_board={},
        ha_requester=source, now_local=now, family_calendar_entity=chosen,
    )
    voice = read_family_calendar(source, entity_id=configured_family_calendar_entity(), now=now)
    assert [entry["title"] for entry in board["events"]] == ["Muziekles"]
    assert [entry["summary"] for entry in voice["events"]] == ["Muziekles"]
    assert calls == [
        ("GET", "/api/states/calendar.fixture"), ("GET", "/api/states"),
        ("GET", "/api/calendars/calendar.fixture"), ("GET", "/api/calendars/calendar.fixture"),
    ]


def test_family_calendar_selection_rejects_missing_or_mismatched_entity(monkeypatch):
    from eva.operations.appliance_family_calendar_setup import validate_family_calendar_selection

    for status, body in [(404, b"{}"), (200, b'{"entity_id":"calendar.someone_else"}')]:
        monkeypatch.setattr("eva.adapters.connectors.home_assistant_service_query.ha_http_request",
                            lambda *args, **kwargs: (status, {}, body))
        with pytest.raises(ValueError, match="niet leesbaar"):
            validate_family_calendar_selection(
                {"family_calendar_entity": "calendar.fixture"},
                "http://homeassistant.local:8123", "fixture-credential",
            )


@pytest.mark.parametrize("day_window", [False, True])
def test_family_calendar_selects_early_rows_but_validates_entire_loopback_response(day_window: bool):
    from datetime import timedelta
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from eva.adapters.connectors.home_assistant_rooms import ha_http_request

    rows = [
        {"summary": f"Afspraak {i}", "location": "Testplek\n boven",
         "start": {"dateTime": (NOW + timedelta(minutes=i)).isoformat()},
         "end": {"dateTime": (NOW + timedelta(minutes=i + 10)).isoformat()}}
        for i in [*range(249, 1, -1), 1, 1]
    ]
    rows[-1]["summary"] = "Zelfde tijd, later in bron"
    calls = []

    class LocalHomeAssistant(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            calls.append(urlsplit(self.path).path)
            assert self.headers["Authorization"] == "Bearer fixture"
            body = json.dumps(rows).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalHomeAssistant) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def request(method, path, timeout):
            status, _, body = ha_http_request(
                f"http://127.0.0.1:{server.server_port}", "fixture", method, path, timeout=timeout,
            )
            return status, body

        def read(*, include_location: bool = False):
            return read_family_calendar(
                request, entity_id="calendar.shared", now=NOW, local_day=NOW.date() if day_window else None,
                limit=5, include_location=include_location,
            )

        try:
            view = read()
            assert view["ok"]
            assert view.get("truncated") is (True if day_window else None)
            assert [r["summary"] for r in view["events"]] == [
                "Afspraak 1", "Zelfde tijd, later in bron", "Afspraak 2", "Afspraak 3", "Afspraak 4",
            ]
            assert all("location" not in r for r in view["events"])
            briefing = read(include_location=True)
            assert briefing["events"] == [{**r, "location": "Testplek boven"} for r in view["events"]]
            rows[-1] = {**rows[0], "end": {"dateTime": "invalid"}}
            assert read() == {
                "ok": False, "reason": "family_calendar_invalid_response", "events": [],
            }
            rows[:] = rows[:5]
            assert len((exact := read())["events"]) == 5
            assert exact.get("truncated") is (False if day_window else None)
            assert calls == ["/api/calendars/calendar.shared"] * 4
        finally:
            server.shutdown()
            worker.join()
