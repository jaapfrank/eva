"""Measure home-state reads on actual personal briefing ticks."""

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
