from datetime import UTC, datetime
from typing import Any
from xml.sax.saxutils import escape

import pytest

from eva.operations.mcp_plugins import vault_protocols
from eva.operations.mcp_plugins.vault_calendar_read import _ics_payload


class _Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return datetime(2026, 12, 7, 18, tzinfo=UTC).astimezone(tz)


ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:fixture-1
DTSTART:20261207T193000Z
DTEND:20261207T203000Z
SUMMARY:Testafspraak
END:VEVENT
END:VCALENDAR
"""
DAV = '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'


class _Vault(vault_protocols.VaultProtocolsMixin):
    def __init__(self, status: int, data: bytes) -> None:
        self.vault = type("Store", (), {"list_metadata": lambda _: {"family": True}})()
        self._get_credentials = lambda _: ("alice", "fixture")
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

        def request(_base: str, method: str, path: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes]:
            self.calls.append((method, path, kwargs))
            return status, {}, data
        self._http_request = request


def _read(hub: _Vault, mode: str = "basic_auth", op: str = "today") -> dict[str, Any]:
    return hub._exec_calendar("family", {"base_url": "https://calendar.example.test/alice/",
                                        "auth_mode": mode, "verify_tls": True}, op, {})


@pytest.fixture(autouse=True)
def _freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vault_protocols, "datetime", _Clock)


def test_caldav_reads_events_with_a_single_bounded_report() -> None:
    rows = (f'{DAV}<d:response><d:href>https://unrelated.example.test/1.ics</d:href><d:propstat>'
            '<d:status>HTTP/1.1 200 OK</d:status><d:prop>'
            f'<c:calendar-data>{escape(ICS.decode())}</c:calendar-data>'
            '</d:prop></d:propstat></d:response></d:multistatus>').encode()
    hub = _Vault(207, rows)
    result = _read(hub)
    assert result["ok"] and [entry["summary"] for entry in result["events"]] == ["Testafspraak"]
    assert len(hub.calls) == 1
    method, path, opts = hub.calls[0]
    assert method == "REPORT" and path == "https://calendar.example.test/alice/"
    assert opts["headers"]["Depth"] == "1"
    assert opts["headers"]["Authorization"].startswith("Basic ")
    assert opts["timeout"] <= 4 and opts["verify_tls"] is True
    assert b'start="20261206T230000Z"' in opts["body_bytes"]
    assert b'end="20261207T230000Z"' in opts["body_bytes"]


def test_public_feed_still_uses_get_without_credentials() -> None:
    hub = _Vault(200, ICS)
    assert _read(hub, "ics_url")["events"][0]["summary"] == "Testafspraak"
    assert len(hub.calls) == 1 and hub.calls[0][0] == "GET"
    assert "Authorization" not in hub.calls[0][2]["headers"]


@pytest.mark.parametrize(("mode", "status", "data"), [
    ("ics_url", 200, b"<html>Login</html>"),
    ("ics_url", 302, b""),
    ("ics_url", 401, b""),
    ("basic_auth", 207, b"<html>Login</html>"),
    ("basic_auth", 207, (DAV + "<d:response><d:status>HTTP/1.1 403 Forbidden</d:status></d:response></d:multistatus>").encode()),
    ("basic_auth", 207, ('<!DOCTYPE x [<!ENTITY x "no">]>' + DAV + "</d:multistatus>").encode()),
])
def test_bad_sources_are_not_reported_as_empty_agendas(mode: str, status: int, data: bytes) -> None:
    result = _read(_Vault(status, data), mode)
    assert result["ok"] is False
    assert "Agenda (0 afspraken)" not in result.get("summary_nl", "")
    assert "calendar.example" not in result["message_nl"]


@pytest.mark.parametrize(("mode", "status", "data"), [
    ("ics_url", 200, b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR"),
    ("basic_auth", 207, (DAV + "</d:multistatus>").encode()),
])
def test_verified_empty_calendar_remains_a_success(mode: str, status: int, data: bytes) -> None:
    result = _read(_Vault(status, data), mode)
    assert result["ok"] is True and result["events"] == []


def test_real_transport_sends_report_to_configured_collection() -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    from eva.operations.mcp_plugins.vault_services import VaultServicesMixin

    requests: list[tuple[str, bytes]] = []
    data = (DAV + '<d:response><d:propstat><d:status>HTTP/1.1 200 OK</d:status><d:prop>'
            f'<c:calendar-data>{escape(ICS.decode())}</c:calendar-data>'
            '</d:prop></d:propstat></d:response></d:multistatus>').encode()

    class _CalendarServer(BaseHTTPRequestHandler):
        def do_REPORT(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"] or "0"))
            requests.append((self.path, body))
            self.send_response(207)
            self.send_header("Content-Type", "application/xml")
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), _CalendarServer) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            hub = _Vault(0, b"")
            hub._http_request = VaultServicesMixin()._http_request
            result = hub._exec_calendar("family", {
                "base_url": f"http://127.0.0.1:{server.server_port}/calendar/fixture/",
                "auth_mode": "basic_auth",
            }, "upcoming", {"days": 7})
            assert result["ok"] and result["events"][0]["summary"] == "Testafspraak"
            assert len(requests) == 1 and requests[0][0] == "/calendar/fixture/"
            assert b'end="20261213T230000Z"' in requests[0][1]
        finally:
            server.shutdown()
            worker.join(timeout=3)


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r", "\v", "\f", "\x1c", "\x85", "\u2028", "\u2029"])
def test_calendar_envelope_checks_only_real_boundary_lines(separator: str) -> None:
    begin, end = "begin:vcalendar", "end:vcalendar"
    body = separator.join((begin, "VERSION:2.0", "X-NOTE:" + ("a" * 32768), end))
    assert _ics_payload(" " + body + " ") == body
    assert _ics_payload(begin + separator + end) == begin + separator + end
    for invalid in ("", begin, end, "x" + body, body + "x",
                    body.replace(begin, begin + " "), body.replace(end, " " + end)):
        with pytest.raises(ValueError, match="Ongeldig iCalendar-antwoord"):
            _ics_payload(invalid)
