"""Dense recurring calendars should retain only the requested earliest items."""

from datetime import UTC, datetime
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Thread
from time import perf_counter
import tracemalloc
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from eva.operations.mcp_plugins.vault_calendar_read import read_vault_calendar


def test_dense_recurrences_preserve_report_order_and_overrides():
    blocks = []
    for i in range(220):
        rows = [f"UID:event-{i:03d}", f"SUMMARY:Fixture {i}", "DTSTART;TZID=Europe/Amsterdam:20260320T090000",
                "DURATION:PT30M", "RRULE:FREQ=DAILY"]
        if i == 1:
            rows.append("EXDATE;TZID=Europe/Amsterdam:20260320T090000")
        blocks.append("BEGIN:VEVENT\r\n" + "\r\n".join(rows) + "\r\nEND:VEVENT")
    blocks.append(
        "BEGIN:VEVENT\r\nUID:event-000\r\nSUMMARY:Moved\r\n"
        "RECURRENCE-ID;TZID=Europe/Amsterdam:20260320T090000\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20260320T083000\r\nDTEND;TZID=Europe/Amsterdam:20260320T084500\r\nEND:VEVENT"
    )
    ics = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "\r\n".join(blocks) + "\r\nEND:VCALENDAR"
    xml = ('<m:multistatus xmlns:m="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
           '<m:response><m:propstat><m:status>HTTP/1.1 200 OK</m:status><m:prop><c:calendar-data>'
           + escape(ics) + '</c:calendar-data></m:prop></m:propstat></m:response></m:multistatus>').encode()
    calls = []

    class LocalCalDav(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_REPORT(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append((self.path, self.headers["Depth"], body))
            self.send_response(207)
            self.send_header("Content-Type", "application/xml")
            self.end_headers()
            self.wfile.write(xml)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalCalDav) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        address = f"http://127.0.0.1:{server.server_port}/calendar"

        def request(url, method, _same_url, *, headers, verify_tls, timeout, body_bytes):
            parsed = urlsplit(url)
            conn = HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
            try:
                conn.request(method, parsed.path, body=body_bytes, headers=headers)
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                conn.close()

        measure = bool(os.getenv("EVA_BENCHMARK_CALENDAR"))
        if measure:
            tracemalloc.start()
        started = perf_counter()
        try:
            result = read_vault_calendar(request, url=address, ics_feed=False, headers={}, verify_tls=True,
                                         now=datetime(2026, 3, 20, 6, tzinfo=UTC), days=30)
        finally:
            if measure:
                print("Calendar bytes peak / wall ms:", tracemalloc.get_traced_memory()[1],
                      round((perf_counter() - started) * 1000))
                tracemalloc.stop()
            server.shutdown()
            worker.join(3)

    assert len(calls) == 1 and calls[0][:2] == ("/calendar", "1")
    assert b'<c:time-range start="20260319T230000Z" end="20260418T220000Z"/>' in calls[0][2]
    assert result["ok"] and result["summary_nl"] == "Agenda (30 afspraken)."
    events = result["events"]
    assert [row["uid"] for row in events] == ["event-000"] + [f"event-{i:03d}" for i in range(2, 31)]
    assert [row["summary"] for row in events] == ["Moved"] + [f"Fixture {i}" for i in range(2, 31)]
    assert {row["start_iso"] for row in events[1:]} == {"2026-03-20T09:00:00+01:00"}
    assert events[0]["start_time"] == "08:30" and events[0]["end_time"] == "08:45"
