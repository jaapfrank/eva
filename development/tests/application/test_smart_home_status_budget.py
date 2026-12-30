"""Measure summary construction on the actual read-only smart-home path."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

from eva.application.conversation import ConversationActionCall
from eva.providers import smart_home_fast_actions as smart_home
from eva.providers.home_assistant import HomeAssistantProviderSettings
from tests.application.test_fast_smart_home_and_stage_show import _private_turn


def test_status_read_formats_only_visible_results(monkeypatch):
    requests = []
    summaries = []
    rows = []
    for i in reversed(range(620)):
        state = "unavailable" if i >= 600 else "on" if i % 2 == 0 else "off"
        rows.append({"entity_id": f"light.fixture_{i:04d}", "state": state,
                     "attributes": {"friendly_name": f"Lamp {i}", "brightness": 128,
                                    "private_attribute": "not for a receipt"}})
    raw = json.dumps(rows).encode()

    class Source(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            requests.append(self.path)
            assert self.path == "/api/states"
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    # The Rust status route calls its formatter directly. A brightness value
    # is converted to a percentage only when that light's summary is built.
    class TracedBrightness(int):
        def __float__(self):
            summaries.append(int(self))
            return float(int(self))

    fetch = smart_home.SmartHomeFastActions._fetch_states

    def traced_fetch(self):
        states = fetch(self)
        for row in states:
            attrs = row["attributes"]
            attrs["brightness"] = TracedBrightness(attrs["brightness"])
        return states

    monkeypatch.setattr(smart_home.SmartHomeFastActions, "_fetch_states", traced_fetch)
    with ThreadingHTTPServer(("127.0.0.1", 0), Source) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            settings = HomeAssistantProviderSettings(
                endpoint_url=f"http://127.0.0.1:{server.server_port}", credential="fixture",
                effects_enabled=False, effect_allowlist=(),
                effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
                event_domains=("light",), api_enabled=True,
            )
            actions = smart_home.SmartHomeFastActions(settings)
            receipt = actions.execute(_private_turn("Welke lampen staan aan?"),
                ConversationActionCall("read-live", smart_home.SMART_HOME_LIVE.name,
                    {"operation": "read_status", "domain": "light", "state": "on"}))
        finally:
            server.shutdown()
            worker.join(3)

    output = receipt.output
    assert requests == ["/api/states"] and output["status"] == "partial" and output["completeness"] == "partial"
    assert output["matched_count"] == 620 and output["unknown_count"] == 20
    assert output["matching_state_count"] == 300
    expected = [{"entity_id": f"light.fixture_{i:04d}", "name": f"Lamp {i}",
                 "state": "on", "brightness_pct": 50} for i in range(0, 40, 2)]
    assert output["entities"] == expected
    assert summaries == [128] * 20
