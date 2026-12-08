"""One isolated channel probe; external source, model decision and receipts are fixtures."""
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from eva.application.telegram_ingress import (
    TelegramCoreReply, TelegramInboundMessage, TelegramIngressJob,
    TelegramIngressWorker, TelegramPrincipalBinding, TelegramPrincipalBindings,
)
from eva.operations.appliance_realtime_voice import _LoopbackEvaVoiceBridge
from test_appliance_wizard import _paired_client, _service


@contextmanager
def _server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(3)


class _TelegramFixture:
    def __init__(self, inbound, decide):
        self.inbound = inbound
        self.decide = decide
        self.deliveries = []
        self.receipts = []

    def next_offset(self):
        return 0

    def poll(self, *, offset):
        assert offset == 0
        return (self.inbound,)

    def admit(self, message, *, principal_id):
        assert principal_id == "person:fixture"
        return TelegramIngressJob(message, principal_id, "admitted", 1)

    def respond(self, message, *, principal_id, audience):
        assert audience.kind == "private_person" and audience.principal_id == principal_id
        text = self.decide(message.text)
        return TelegramCoreReply("telegram:101", "telegram:101:102", text, sha256(text.encode()).hexdigest())

    def prepare_reply(self, job, reply, *, now):
        return TelegramIngressJob(job.message, job.principal_id, "prepared", 2, reply)

    def claim_delivery(self, job, *, now):
        return TelegramIngressJob(job.message, job.principal_id, "claimed", 3, job.reply)

    def send_reply(self, message, text):
        assert message == self.inbound
        self.deliveries.append(text)
        return "telegram:101:104"

    def acknowledge_delivery(self, job, receipt, *, now):
        self.receipts.append(receipt)


@pytest.mark.parametrize(("question", "effect", "silent", "outage"), [
    ("Hoe warm is het in de woonkamer?", False, False, False),
    ("Welke lampen staan er aan?", False, False, False),
    ("Hoeveel netwerkapparaten zijn er online?", False, False, True),
    ("Wat zegt de thermostaat in de woonkamer?", False, False, True),
    ("Doe de lampen in de keuken uit en bevestig het", True, False, False),
    ("Doe de lampen in de keuken uit", True, True, False),
    ("Schakel het keukenlicht uit", True, False, "drop_reply"),
])
def test_same_verified_command_enters_core_without_local_provider_dispatch(
    tmp_path, monkeypatch, question, effect, silent, outage,
):
    core_calls, source_calls, timings = [], [], {}
    state = {"light": "on"}

    class Source(BaseHTTPRequestHandler):
        def do_GET(self):
            source_calls.append(("GET", self.path))
            if self.path == "/network-fixture/health":
                self._send({"online": 3})
                return
            assert self.path.startswith("/api/states")
            if outage is True:
                self.send_error(503)
                return
            lamp = {"entity_id": "light.keuken", "state": state["light"],
                    "attributes": {"friendly_name": "Keuken"}}
            payload = lamp if self.path.endswith("/light.keuken") else [
                lamp,
                {"entity_id": "climate.woonkamer", "state": "heat",
                 "attributes": {"friendly_name": "Woonkamer", "current_temperature": 21.5}},
            ]
            self._send(payload)

        def do_POST(self):
            assert self.path == "/api/services/light/turn_off"
            assert json.loads(self.rfile.read(int(self.headers["Content-Length"])))["entity_id"] in ("light.keuken", ["light.keuken"])
            source_calls.append(("POST", self.path))
            state["light"] = "off"
            self._send([])

        def _send(self, payload):
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with _server(Source) as source_url:
        def decide(text):
            assert text.endswith(question)
            if effect:
                req = Request(source_url + "/api/services/light/turn_off",
                              data=b'{"entity_id":"light.keuken"}', method="POST")
                with urlopen(req, timeout=2) as res:
                    assert res.status == 200
                with urlopen(source_url + "/api/states/light.keuken", timeout=2) as res:
                    assert json.load(res)["state"] == "off"
                return "De testlamp in de keuken is uit."
            if "netwerkapparaten" in question:
                with urlopen(source_url + "/network-fixture/health", timeout=2) as res:
                    online = json.load(res)["online"]
                return f"Er zijn {online} testapparaten online."
            try:
                with urlopen(source_url + "/api/states", timeout=2) as res:
                    states = json.load(res)
            except HTTPError as error:
                assert error.code == 503
                return "Home Assistant is tijdelijk niet bereikbaar."
            return ("De testruimte is 21,5 graden." if states[1]["attributes"]["current_temperature"] == 21.5
                    and "warm" in question else "De testlamp in de keuken staat aan.")

        class Core(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                core_calls.append((self.path, body))
                decided = decide(body["text"])
                if outage == "drop_reply":
                    self.close_connection = True
                    return
                grounded = {"contract": "EvaInternalGroundedReply/v1", "text": decided}
                if silent:
                    grounded.update({"text": "Opdracht uitgevoerd.", "response_mode": "silent"})
                reply = json.dumps(grounded).encode() + b"\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        with _server(Core) as core_url:
            svc = _service(tmp_path)
            svc.core_base_url = core_url
            client = _paired_client(svc)
            svc.dry_run_apply = False
            (svc._secrets_dir() / "dashboard-token").write_text("fixture-dashboard-token-not-for-production")
            monkeypatch.setattr(svc._fastpath, "_ha_connection_params", lambda: (source_url, "fixture", True))
            monkeypatch.setattr(svc, "_runtime_health", lambda: {
                "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
            })
            monkeypatch.setattr(svc, "_recent_live_speaker_match", lambda **_: {
                "status": "household_voice_candidate", "member_id": "owner-fixture",
                "display_name": "Fixture-eigenaar",
            })
            start = time.monotonic()
            response = client.post("/internal/v1/appliance/living/turn-stream", json={
                "text": question, "channel": "🖥️ Wandscherm",
            })
            assert response.status_code == 200
            events = [json.loads(line) for line in response.text.splitlines()]
            assert events[-1]["ok"] is (outage != "drop_reply")
            typed = events[-1]["reply_text"]
            if silent:
                assert events[-1]["response_mode"] == "silent"
                assert all(event["type"] not in {"speech_clause", "delta"} for event in events)
            timings["text"] = round((time.monotonic() - start) * 1000, 1)
            assert state["light"] == ("off" if effect else "on")
            state["light"] = "on"

            bridge = _LoopbackEvaVoiceBridge(svc._execute_codex_voice_delegation)
            lease = bridge.new_worker()
            lease.activate("fixture-wall-speaker", is_worker_alive=lambda: True, lifetime_seconds=20)
            addr = urlsplit(bridge.ensure_started())
            conn = http.client.HTTPConnection(addr.hostname, addr.port, timeout=5)
            try:
                start = time.monotonic()
                conn.request("POST", "/v1/responses", json.dumps({
                    "input": [{"role": "user", "content": question}],
                }), {"X-Eva-Voice-Bridge": lease.secret})
                spoken = [json.loads(line[6:])["delta"]
                          for line in conn.getresponse().read().decode().splitlines()
                          if line.startswith("data: ") and '"response.output_text.delta"' in line]
                timings["voice_bridge"] = round((time.monotonic() - start) * 1000, 1)
            finally:
                conn.close()
                lease.revoke()
                assert bridge._server is not None
                bridge._server.shutdown()
                bridge._server.server_close()
            assert state["light"] == ("off" if effect else "on")
            state["light"] = "on"

            telegram = _TelegramFixture(TelegramInboundMessage(
                1, "101", 102, 101, datetime.now(UTC).replace(microsecond=0), question,
            ), decide)
            worker = TelegramIngressWorker(telegram, telegram, telegram, TelegramPrincipalBindings((
                TelegramPrincipalBinding(101, "person:fixture", ("101",)),
            )))
            start = time.monotonic()
            assert worker.run_once() == "processed"
            timings["telegram"] = round((time.monotonic() - start) * 1000, 1)
            assert state["light"] == ("off" if effect else "on")
            print(json.dumps({"question": question, "fixture_ms": timings, "wizard_core_calls": len(core_calls),
                              "source_calls": len(source_calls), "wall_silent": silent}))
            assert telegram.receipts == ["telegram:101:104"]
            assert [path for path, _ in core_calls] == ["/internal/v1/dashboard/conversation/respond"] * 2
            if silent:
                assert spoken == [typed] == [""]
                assert telegram.deliveries == ["De testlamp in de keuken is uit."]
            elif outage == "drop_reply":
                assert "geen bevestigd antwoord" in typed
                assert len(spoken) == 1 and "geen bevestigd antwoord" in spoken[0]
                assert telegram.deliveries == ["De testlamp in de keuken is uit."]
            else:
                assert spoken == [typed] == telegram.deliveries
            assert source_calls.count(("POST", "/api/services/light/turn_off")) == (3 if effect else 0)
            if outage is True:
                expected_path = "/network-fixture/health" if "netwerkapparaten" in question else "/api/states"
                assert source_calls == [("GET", expected_path)] * 3


def test_natural_grocery_turn_uses_existing_core_capability(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    client = _paired_client(svc)
    svc.dry_run_apply = False
    (svc._secrets_dir() / "dashboard-token").write_text("fixture-dashboard-token-not-for-production")
    question = "Zet verse bananen op het boodschappenlijstje"
    calls = []

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            result = svc._integration_hub().handle_family_board_tool({
                "actie": "boodschap_toevoegen", "tekst": "Verse bananen", "voor_wie": "Gezin", "detail": "",
            })
            assert result["ok"] is True
            response = {"contract": "EvaInternalGroundedReply/v1", "text": "Verse bananen staan op de lijst."}
            data = json.dumps(response).encode() + b"\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with _server(Core) as core_url:
        svc.core_base_url = core_url
        monkeypatch.setattr(svc, "_runtime_health", lambda: {
            "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
        })
        result = client.post("/internal/v1/appliance/living/turn", json={"text": question})
        assert result.status_code == 200 and result.json()["ok"] is True
        assert calls == [{"text": question}]
        assert [row["label"] for row in result.json()["stage"]["family_board"]["groceries"]] == ["Verse bananen"]


def test_local_screen_intent_does_not_consume_a_compound_turn(tmp_path):
    svc = _service(tmp_path)
    local = svc._fastpath.try_fast_conversational_turn
    assert local("Open het dashboard", local_controls_only=True)["navigate_url"] == "/wand"
    assert local("Ga terug naar 3D Eva", local_controls_only=True)["navigate_url"] == "/?kiosk=1&stage=1"
    assert local("Sluit het gesprek af", local_controls_only=True)["close_live_session"] is True
    for question in (
        "Open het dashboard en lees de thermostaat",
        "Kun je het dashboard openen?",
        "Open het dashboard niet",
        "Als ik zeg open het dashboard, wat doe je dan?",
    ):
        assert local(question, local_controls_only=True) is None
