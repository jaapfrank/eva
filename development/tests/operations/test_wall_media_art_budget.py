"""Measure single-cover requests through the paired Wizard and HA HTTP client."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from tests.api.test_appliance_wizard import _paired_client, _service


def test_wall_cover_requests_only_required_source_state(tmp_path, monkeypatch):
    eid = "media_player.fixture"
    art_path = f"/api/media_player_proxy/{eid}?token=fixture-art"
    states = []
    calls = []
    art = b"\xff\xd8synthetic JPEG content\xff\xd9"
    mode = "normal"
    unrelated = [{"entity_id": f"sensor.fixture_{i}", "state": "ok",
                  "attributes": {"friendly_name": f"Test sensor {i}", "payload": "x" * 140}}
                 for i in range(600)]

    class HomeAssistant(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            calls.append(self.path)
            assert self.headers["Authorization"] == "Bearer fixture"
            if self.path == art_path:
                status, content_type, body = 200, ("text/plain" if mode == "non-image" else "image/jpeg"), art
            elif self.path in {"/api/states", f"/api/states/{eid}"}:
                row = {"entity_id": "media_player.other" if mode == "different-player" else eid,
                       "state": "playing", "attributes": {"entity_picture": art_path}}
                if self.path == "/api/states":
                    status, body = 200, json.dumps(unrelated + ([row] if mode != "missing" else [])).encode()
                else:
                    status, body = (404, b"{}") if mode == "missing" else (200, json.dumps(row).encode())
                states.append(len(body))
                content_type = "application/json"
            else:
                status, content_type, body = 404, "application/json", b"{}"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    svc = _service(tmp_path)
    token_file = tmp_path / "ha-fixture-token"
    token_file.write_text("fixture", encoding="utf-8")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_TOKEN_FILE", str(token_file))
    route = "/internal/v1/appliance/wall-dashboard/media-art"
    with ThreadingHTTPServer(("127.0.0.1", 0), HomeAssistant) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", f"http://127.0.0.1:{server.server_port}")
        try:
            with _paired_client(svc) as client:
                response = client.get(route, params={"entity_id": eid})
                assert response.status_code == 200 and response.content == art
                assert response.headers["content-type"] == "image/jpeg"
                assert response.headers["cache-control"] == "private, max-age=30"
                source_path = f"/api/states/{eid}"
                assert calls == [source_path, art_path]
                print("Album art supporting state response bytes:", states[0])
                calls.clear()
                mode = "missing"
                assert client.get(route, params={"entity_id": eid}).status_code == 404
                assert calls == [source_path]
                calls.clear()
                mode = "different-player"
                assert client.get(route, params={"entity_id": eid}).status_code == 404
                assert calls == [source_path]
                calls.clear()
                mode = "non-image"
                assert client.get(route, params={"entity_id": eid}).status_code == 404
                assert calls == [source_path, art_path]
                calls.clear()
                client.cookies.clear()
                assert client.get(route, params={"entity_id": eid}).status_code == 401
                assert calls == []
        finally:
            server.shutdown()
            worker.join(3)


def test_stage_media_refresh_is_shared_only_with_same_installation(tmp_path, monkeypatch):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event
    from eva.operations import wall_dashboard_boards as boards

    started = Event()
    waiting = Event()
    leave = Event()
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    calls = []

    class ObservedFuture(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout=timeout)

    def fake_refresh(root):
        calls.append(root)
        if root == first_root:
            started.set()
            assert leave.wait(timeout=5)
        return {"playing": True, "players": [{"title": root.name}]}

    monkeypatch.setattr(boards, "Future", ObservedFuture)
    monkeypatch.setattr(boards, "_read_stage_now_playing", fake_refresh)
    get = boards.get_stage_now_playing_cached
    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(get, first_root)
        try:
            assert started.wait(timeout=3)
            follower = pool.submit(get, first_root)
            assert waiting.wait(timeout=3)
            assert get(first_root, guest_mode=True) == {"playing": False, "players": []}
            second = pool.submit(get, second_root)
            assert second.result(timeout=3)["players"] == [{"title": "second"}]
            assert not follower.done()
        finally:
            leave.set()
        result = first.result(timeout=3)
        assert result["players"] == [{"title": "first"}]
        assert follower.result(timeout=3) == result
        assert calls == [first_root, second_root]
    assert get(first_root) == result
    assert len(calls) == 2
    assert get(first_root, ttl_s=0) == result
    assert calls == [first_root, second_root, first_root]


def test_stage_media_failed_refresh_does_not_block_retry(tmp_path, monkeypatch):
    import pytest
    from eva.operations import wall_dashboard_boards as boards

    def broken(_root):
        raise OSError("fixture unable to read credentials")

    monkeypatch.setattr(boards, "_read_stage_now_playing", broken)
    with pytest.raises(OSError, match="fixture"):
        boards.get_stage_now_playing_cached(tmp_path)
    monkeypatch.setattr(boards, "_read_stage_now_playing", lambda _: {"playing": False, "players": []})
    assert boards.get_stage_now_playing_cached(tmp_path) == {"playing": False, "players": []}
