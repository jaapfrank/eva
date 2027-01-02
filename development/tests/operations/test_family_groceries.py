from __future__ import annotations

import json
from pathlib import Path

import pytest

from eva.adapters.connectors import home_assistant_rooms as ha_transport
from eva.operations.mcp_plugins import UniversalIntegrationHub


@pytest.fixture
def shared_list(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", "http://ha.invalid:8123")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_EFFECTS_ENABLED", "true")
    monkeypatch.delenv("EVA_HOME_ASSISTANT_GROCERY_ENTITY", raising=False)
    monkeypatch.delenv("EVA_HOME_ASSISTANT_TOKEN_FILE", raising=False)
    monkeypatch.setattr("eva.operations.ha_headless_pairing.is_headless_ha_blocked", lambda _: False)
    (tmp_path / "secrets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "secrets" / "home-assistant-token").write_text("fixture", encoding="utf-8")
    rows = [
        {"uid": "a", "summary": "Melk", "status": "needs_action"},
        {"uid": "b", "summary": "Melk", "status": "completed"},
    ]
    calls = []

    def request(url, token, method, path, *, body, timeout):
        assert (url, token, method) == ("http://ha.invalid:8123", "fixture", "POST")
        op = path.split("/")[-1]
        assert body["entity_id"] == "todo.shopping_list"
        calls.append((op, body))
        if op == "get_items?return_response":
            assert body["status"] == ["needs_action", "completed"]
            data = {"service_response": {"todo.shopping_list": {"items": rows}}}
            return 200, {}, json.dumps(data).encode()
        if op == "update_item":
            next(row for row in rows if row["uid"] == body["item"])["status"] = body["status"]
        if op == "remove_item":
            rows[:] = [row for row in rows if row["uid"] != body["item"]]
        if op == "add_item":
            rows.append({"uid": "c", "summary": body["item"], "status": "needs_action"})
        return 200, {}, b"[]"

    monkeypatch.setattr(ha_transport, "ha_http_request", request)
    return UniversalIntegrationHub(tmp_path), rows, calls


def test_model_receives_checked_mutation_without_the_unrelated_household_snapshot(shared_list):
    from eva.operations.mcp_plugins.tool_handlers import beheer_gezinsbord

    hub, rows, calls = shared_list
    result = beheer_gezinsbord(hub, {"actie": "boodschap_toevoegen", "tekst": "Brood"})
    assert result == {"ok": True, "actie": "boodschap_toevoegen", "verified_by": "home_assistant_readback"}
    assert len(calls) == 3  # read, write, read back
    assert rows[-1]["summary"] == "Brood"
    assert "gezinsbord" in beheer_gezinsbord(hub, {"actie": "overzicht"})


def test_home_assistant_is_the_source_for_screen_and_family_tool(shared_list):
    hub, rows, calls = shared_list
    hub.family_board_file.write_text('{"groceries":[{"id":"local","label":"Oud"}]}', encoding="utf-8")
    raw_local = hub.family_board_file.read_bytes()
    assert [g["id"] for g in hub.get_family_board()["groceries"]] == ["ha:a", "ha:b"]
    assert hub.mutate_family_board_ui({"op": "toggle_grocery", "id": "ha:a", "done": True})["ok"]
    assert rows[0]["status"] == "completed"
    assert hub.mutate_family_board_ui({"op": "toggle_grocery", "id": "ha:a", "done": False})["ok"]
    assert rows[0]["status"] == "needs_action"
    assert hub.mutate_family_board_ui({"op": "remove_grocery", "id": "ha:b"})["ok"]
    assert [row["uid"] for row in rows] == ["a"]
    assert hub.handle_family_board_tool({"actie": "boodschap_toevoegen", "tekst": "Brood"})["ok"]
    assert rows[1]["summary"] == "Brood"
    assert hub.handle_family_board_tool({"actie": "boodschap_afvinken", "tekst": "Brood"})["ok"]
    assert rows[1]["status"] == "completed"
    assert not hub.mutate_family_board_ui({"op": "remove_grocery", "id": "local"})["ok"]
    rows.append({"uid": "outside", "summary": "Yoghurt", "status": "needs_action"})
    assert hub.get_family_board()["groceries"][-1]["label"] == "Yoghurt"
    assert hub.family_board_file.read_bytes() == raw_local


def test_ha_outage_never_mutates_an_eva_shadow_list(shared_list, monkeypatch):
    hub, _, _ = shared_list
    monkeypatch.setattr(ha_transport, "ha_http_request", lambda *_a, **_kw: (0, {}, b""))
    assert hub.get_family_board()["grocery_error"]
    assert not hub.mutate_family_board_ui({"kind": "grocery", "text": "Boter"})["ok"]
    assert not hub.family_board_file.exists()


def test_ha_readonly_and_guest_guards_block_writes(shared_list, monkeypatch):
    hub, _, calls = shared_list
    monkeypatch.setenv("EVA_HOME_ASSISTANT_EFFECTS_ENABLED", "false")
    assert not hub.mutate_family_board_ui({"op": "remove_grocery", "id": "ha:b"})["ok"]
    assert calls and all(op == "get_items?return_response" for op, _ in calls)
    calls.clear()
    monkeypatch.setenv("EVA_HOME_ASSISTANT_EFFECTS_ENABLED", "true")
    monkeypatch.setattr("eva.operations.ha_headless_pairing.is_headless_ha_blocked", lambda _: True)
    assert hub.get_family_board()["groceries"] == []
    assert not hub.mutate_family_board_ui({"kind": "grocery", "text": "Brood"})["ok"]
    assert calls == []


def test_local_legacy_grocery_does_not_reappear_after_removal(tmp_path: Path, monkeypatch):
    from eva.application.holostage import HoloStageManager

    monkeypatch.setenv("EVA_HOME_ASSISTANT_GROCERY_ENTITY", "local")
    hub = UniversalIntegrationHub(tmp_path)
    HoloStageManager(hub.mp_dir).add_shopping_item(label="Oude boodschap")
    item = hub.get_family_board()["groceries"][0]
    assert hub.mutate_family_board_ui({"op": "toggle_grocery", "id": item["id"], "done": True})["ok"]
    assert hub.get_family_board()["groceries"][0]["done"]
    assert hub.mutate_family_board_ui({"op": "remove_grocery", "id": item["id"]})["ok"]
    assert hub.get_family_board()["groceries"] == []


def test_only_verified_absence_falls_back_to_local(shared_list, monkeypatch):
    hub, _, _ = shared_list

    def missing(_url, _token, method, path, **_kw):
        assert "todo" in path
        return (404 if method == "GET" else 400), {}, b""

    monkeypatch.setattr(ha_transport, "ha_http_request", missing)
    assert hub.mutate_family_board_ui({"kind": "grocery", "text": "Boter"})["ok"]
    assert hub.get_family_board()["groceries"][0]["label"] == "Boter"
    monkeypatch.setenv("EVA_HOME_ASSISTANT_GROCERY_ENTITY", "todo.gezin")
    assert hub.get_family_board()["grocery_error"]
    assert not hub.mutate_family_board_ui({"kind": "grocery", "text": "Brood"})["ok"]


def test_success_response_without_state_change_is_not_confirmed(shared_list, monkeypatch):
    hub, _, _ = shared_list
    original = ha_transport.ha_http_request

    def ignored(url, token, method, path, **kwargs):
        if path.endswith("/remove_item"):
            return 200, {}, b"[]"
        return original(url, token, method, path, **kwargs)

    monkeypatch.setattr(ha_transport, "ha_http_request", ignored)
    assert not hub.mutate_family_board_ui({"op": "remove_grocery", "id": "ha:b"})["ok"]
    assert len(hub.get_family_board()["groceries"]) == 2


def test_family_board_skips_old_stage_groceries_when_ha_has_the_list(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from eva.operations.mcp_plugins import family_and_memory

    route = "/api/services/todo/get_items?return_response"
    methods = []
    mode = "home"

    class HomeAssistant(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, status, value):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):  # noqa: N802
            methods.append((self.command, self.path))
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request == {"entity_id": "todo.shopping_list", "status": ["needs_action", "completed"]}
            assert self.headers["Authorization"] == "Bearer fixture"
            if mode != "home":
                self.respond(400 if mode == "missing" else 503, {})
                return
            self.respond(200, {"service_response": {"todo.shopping_list": {"items": [
                {"uid": "shared", "summary": "Melk", "status": "needs_action"},
            ]}}})

        def do_GET(self):  # noqa: N802
            methods.append((self.command, self.path))
            self.respond(404, {})

    hub = UniversalIntegrationHub(tmp_path)
    token_file = tmp_path / "fixture-ha-token"
    token_file.write_text("fixture", encoding="utf-8")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("EVA_HOME_ASSISTANT_EFFECTS_ENABLED", "true")
    monkeypatch.delenv("EVA_HOME_ASSISTANT_GROCERY_ENTITY", raising=False)
    monkeypatch.setattr("eva.operations.ha_headless_pairing.is_headless_ha_blocked", lambda _: False)
    legacy_path = hub.mp_dir / "holostage-state.json"
    legacy_path.write_text(json.dumps({
        "shopping_list": [{"item_id": "legacy", "label": "Oud"}],
        "unrelated_stage_fixture": "x" * 400_000,
    }), encoding="utf-8")
    hub.family_board_file.write_text(json.dumps({
        "focus_items": [{"id": "focus", "label": "Huiswerk"}],
        "pinned_note": {"text": "Denk aan de sleutels", "for_whom": "Gezin", "updated_at": ""},
    }), encoding="utf-8")
    old_loads = []
    actual = family_and_memory.read_private_json

    def track_load(path, *args):
        if path == legacy_path:
            old_loads.append(path)
        return actual(path, *args)

    monkeypatch.setattr(family_and_memory, "read_private_json", track_load)
    with ThreadingHTTPServer(("127.0.0.1", 0), HomeAssistant) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", f"http://127.0.0.1:{server.server_port}")
        try:
            assert hub.get_family_board() == {
                "contract": "EvaFamilyBoard/v1",
                "groceries": [{"id": "ha:shared", "label": "Melk", "detail": "", "for_whom": "Gezin", "done": False}],
                "focus_items": [{"id": "focus", "label": "Huiswerk"}],
                "pinned_note": {"text": "Denk aan de sleutels", "for_whom": "Gezin", "updated_at": ""},
                "grocery_source": "home_assistant",
                "grocery_writable": True,
            }
            assert methods == [("POST", route)] and not old_loads

            mode = "outage"
            unavailable = hub.get_family_board()
            assert unavailable["grocery_error"] and unavailable["groceries"] == [] and not old_loads
            assert methods == [("POST", route)] * 2

            monkeypatch.setattr("eva.operations.ha_headless_pairing.is_headless_ha_blocked", lambda _: True)
            private = hub.get_family_board()
            assert private["grocery_error"] and private["groceries"] == [] and not old_loads
            assert methods == [("POST", route)] * 2

            mode = "missing"
            monkeypatch.setattr("eva.operations.ha_headless_pairing.is_headless_ha_blocked", lambda _: False)
            assert hub.get_family_board()["groceries"][0]["id"] == "grc_legacy"
            assert old_loads == [legacy_path]
            assert methods == [("POST", route)] * 3 + [("GET", "/api/states/todo.shopping_list")]
        finally:
            server.shutdown()
            worker.join()


def test_grocery_settings_reuse_file_snapshot_within_one_request_only(tmp_path: Path, monkeypatch) -> None:
    from eva.operations.ha_family_groceries import configured_ha_groceries

    keys = ("EVA_HOME_ASSISTANT_URL", "EVA_HOME_ASSISTANT_TOKEN_FILE",
            "EVA_HOME_ASSISTANT_EFFECTS_ENABLED", "EVA_HOME_ASSISTANT_GROCERY_ENTITY")
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    env = tmp_path / "runtime.env"
    env.write_text("EVA_HOME_ASSISTANT_URL=http://fixture.invalid:8123\n"
                   "EVA_HOME_ASSISTANT_EFFECTS_ENABLED='true'\n", encoding="utf-8")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "home-assistant-token").write_text("fixture", encoding="utf-8")

    original = Path.read_text
    reads = []

    def counted(path, *args, **kwargs):
        if path == env:
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    first = configured_ha_groceries(tmp_path)
    assert first is not None
    assert (first.entity, first.url, first.token, first.writable) == (
        "todo.shopping_list", "http://fixture.invalid:8123", "fixture", True,
    )
    assert len(reads) == 2

    env.write_text("EVA_HOME_ASSISTANT_URL=http://fixture.invalid:8123\n"
                   "EVA_HOME_ASSISTANT_GROCERY_ENTITY='todo.updated'\n"
                   "EVA_HOME_ASSISTANT_EFFECTS_ENABLED=false\n", encoding="utf-8")
    next_request = configured_ha_groceries(tmp_path)
    assert next_request is not None and next_request.entity == "todo.updated" and not next_request.writable

    monkeypatch.setenv("EVA_HOME_ASSISTANT_GROCERY_ENTITY", "local")
    reads.clear()
    assert configured_ha_groceries(tmp_path) is None
    assert reads == []

    monkeypatch.setenv("EVA_HOME_ASSISTANT_GROCERY_ENTITY", "other.invalid")
    invalid = configured_ha_groceries(tmp_path)
    assert invalid is not None and invalid.entity == "" and invalid.url == "" and not invalid.writable
