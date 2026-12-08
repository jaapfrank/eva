"""Grouped recorder reads through the real Home Assistant HTTP adapter."""
import asyncio
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from eva.adapters.connectors.home_assistant import HomeAssistantConfig, HomeAssistantToolAdapter


@pytest.mark.parametrize("mode", ["normal", "missing", "duplicate", "foreign", "mixed", "unlabeled", "overflow"])
def test_group_history_binds_one_response_to_the_requested_members(mode: str):
    requested = tuple(f"light.fixture_{i}" for i in range(8))
    calls: list[tuple[str, ...]] = []

    class LocalHomeAssistant(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            target = urlsplit(self.path)
            assert self.headers["Authorization"] == "Bearer fixture"
            if target.path == "/api/config":
                calls.append(("config",))
                body = b'{"time_zone":"Europe/Amsterdam"}'
            else:
                assert target.path.startswith("/api/history/period/")
                query = parse_qs(target.query, keep_blank_values=True)
                assert {"minimal_response", "no_attributes", "end_time"} <= query.keys()
                selected = tuple(query["filter_entity_id"][0].split(","))
                assert selected == requested or len(selected) == 1 and selected[0] in requested
                calls.append(selected)
                series = [
                    [{"entity_id": key, "state": "off", "last_changed": "2026-12-07T01:00:00Z"},
                     {"state": "on", "last_changed": "2026-12-07T03:00:00Z"},
                     {"state": "off", "last_changed": "2026-12-07T04:30:00Z"}]
                    for key in reversed(selected)
                ]
                if len(selected) > 1:
                    if mode == "missing":
                        series.pop()
                    elif mode == "duplicate":
                        series[0][0]["entity_id"] = requested[0]
                    elif mode == "foreign":
                        series[0][0]["entity_id"] = "light.not_requested"
                    elif mode == "mixed":
                        series[0][1]["entity_id"] = requested[0]
                    elif mode == "unlabeled":
                        series[0][0].pop("entity_id")
                body = b" " * 1_048_577 if len(selected) > 1 and mode == "overflow" else json.dumps(series).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalHomeAssistant) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        adapter = HomeAssistantToolAdapter(HomeAssistantConfig(f"http://127.0.0.1:{server.server_port}", "fixture"))

        def read():
            return asyncio.run(adapter.history_group(
                entity_ids=requested, period="yesterday", transition_to="off",
                observed_at=datetime(2026, 12, 8, 7, tzinfo=UTC),
            ))

        try:
            if mode not in {"normal", "overflow"}:
                with pytest.raises(RuntimeError, match="history"):
                    read()
                assert calls == [("config",), requested]
            else:
                result = read()
                assert result["entity_ids"] == list(requested)
                assert result["matches"] == [{
                    "changed_at": "2026-12-07T05:30:00+01:00", "from": "on",
                    "stable_for_seconds": 66_600, "to": "off",
                }]
                assert calls[:2] == [("config",), requested]
                assert sorted(calls[2:]) == ([(eid,) for eid in requested] if mode == "overflow" else [])
        finally:
            server.shutdown()
            worker.join()
