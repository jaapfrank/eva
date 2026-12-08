from datetime import date, datetime
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from eva.operations.wall_calendar_read import WallCalendarCoverage, read_wall_calendar_day
from eva.operations.wall_dashboard import WallDashboardStore, build_wall_dashboard_snapshot


DAY = date(2026, 12, 9)


def test_same_home_assistant_appointment_as_wall_snapshot(tmp_path: Path) -> None:
    calls: list[str] = []

    class HomeAssistant(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            route = urlsplit(self.path).path
            calls.append(route)
            fixtures = {
                "/api/states": b'[{"entity_id":"calendar.fixture","state":"off"}]',
                "/api/calendars/calendar.fixture": (
                    b'[{"summary":"Proefafspraak","location":"Niet voorlezen",'
                    b'"start":{"dateTime":"2026-12-09T10:00:00+01:00"},'
                    b'"end":{"dateTime":"2026-12-09T10:30:00+01:00"}}]'
                ),
            }
            self.send_response(200 if route in fixtures else 404)
            self.end_headers()
            self.wfile.write(fixtures.get(route, b""))

    with ThreadingHTTPServer(("127.0.0.1", 0), HomeAssistant) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def fixture(method: str, path: str, timeout: float) -> tuple[int, bytes]:
            assert method == "GET" and 0 < timeout <= 2.5
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)
            try:
                conn.request(method, path)
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()

        def fetch(coverage: WallCalendarCoverage) -> dict:
            return build_wall_dashboard_snapshot(
                store=WallDashboardStore(tmp_path / "wall.json"), family_board={},
                ha_requester=fixture, now_local=datetime.fromisoformat("2026-12-08T19:00:00+01:00"),
                calendar_coverage=coverage,
            )

        try:
            assert read_wall_calendar_day(fetch, day=DAY, check_turn=lambda: True) == {
                "ok": True, "local_date": "2026-12-09", "truncated": False, "complete": True,
                "events": [{"title": "Proefafspraak", "all_day": False, "start_time": "10:00"}],
            }
        finally:
            server.shutdown()
            worker.join(timeout=3)
    assert calls == ["/api/states", "/api/calendars/calendar.fixture"]


def test_gate_denies_before_source_or_after_revocation() -> None:
    calls: list[str] = []
    state = iter((True, False))
    assert read_wall_calendar_day(
        lambda _: pytest.fail("guest must not read the wall projection"), day=DAY,
        check_turn=lambda: False,
    ) == {"ok": False, "reason": "wall_calendar_not_authorized"}

    def fetch(_: WallCalendarCoverage):
        calls.append("projection")
        return {"events": [{"title": "Not to be read"}]}

    assert read_wall_calendar_day(fetch, day=DAY, check_turn=lambda: next(state)) == {
        "ok": False, "reason": "wall_calendar_not_authorized",
    }
    assert calls == ["projection"]


def test_missing_or_unconfirmed_source_is_not_an_empty_day() -> None:
    snapshot = {
        "config": {"widgets": [{"type": "calendar", "enabled": True}]},
        "home_assistant": {"connected": True},
        "events": [{"source": "wall", "title": "Not Home Assistant", "date": DAY.isoformat()}],
    }
    assert read_wall_calendar_day(lambda _: snapshot, day=DAY, check_turn=lambda: True) == {
        "ok": False, "reason": "wall_calendar_no_confirmed_rows",
    }
    snapshot["home_assistant"] = {"connected": False}
    assert read_wall_calendar_day(lambda _: snapshot, day=DAY, check_turn=lambda: True) == {
        "ok": False, "reason": "wall_calendar_unavailable",
    }
    snapshot["config"] = {"widgets": [{"type": "calendar", "enabled": False}]}
    assert read_wall_calendar_day(lambda _: snapshot, day=DAY, check_turn=lambda: True) == {
        "ok": False, "reason": "wall_calendar_not_visible",
    }

@pytest.mark.parametrize(("status", "data", "complete"), [
    (200, b"[]", True), (503, b"[]", False), (200, b"{}", False),
    (200, b"[null]", False), (200, b"[" + b"{}," * 40 + b"{}]", False),
])
def test_empty_day_requires_fresh_complete_source(
    tmp_path: Path, status: int, data: bytes, complete: bool,
) -> None:
    def fixture(method: str, path: str, timeout: float) -> tuple[int, bytes]:
        if path == "/api/states":
            return 200, b'[{"entity_id":"calendar.fixture","state":"off"}]'
        return status, data

    def fetch(coverage: WallCalendarCoverage | None = None) -> dict:
        return build_wall_dashboard_snapshot(
            store=WallDashboardStore(tmp_path / "wall.json"), family_board={},
            ha_requester=fixture, now_local=datetime.fromisoformat("2026-12-08T19:00:00+01:00"),
            calendar_coverage=coverage,
        )

    public = fetch()

    def compare(coverage: WallCalendarCoverage) -> dict:
        snapshot = fetch(coverage)
        assert public == snapshot
        assert not coverage.covers(date(2027, 1, 1))
        return snapshot

    result = read_wall_calendar_day(compare, day=DAY, check_turn=lambda: True)
    assert result["ok"] is complete
    if complete:
        assert result["events"] == []
