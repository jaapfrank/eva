"""Board light controls run exclusively against synthetic HA rows."""
import json
from types import SimpleNamespace

import pytest

from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML
from eva.operations import wall_dashboard as wall, wall_light_rooms as rooms
from eva.operations.appliance_setup import ApplianceSetupError


def test_registry_uses_entity_over_device_and_keeps_all_areas(monkeypatch):
    from contextlib import nullcontext
    from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter

    areas = [{"area_id": str(i), "name": f"Room {i}"} for i in range(18)]
    devices = [{"id": "device", "area_id": "1"}]
    entities = [{"entity_id": "light." + name, "device_id": "device", **extras}
        for name, extras in [("a", {}), ("b", {"area_id": "2"}), ("group", {"platform": "group"}),
        ("hidden", {"hidden_by": "user"}), ("disabled", {"disabled_by": "integration"}),
        ("led_ring", {}), ("hue", {}), ("loose", {"device_id": None})]]
    monkeypatch.setattr(HomeAssistantAdminAdapter, "_session", lambda *a, **k: nullcontext())
    monkeypatch.setattr(HomeAssistantAdminAdapter, "_command", lambda self, sock, i, *a, **k: [areas, devices, entities][i-1])
    registry = rooms._registry("http://fixture.invalid", "fake")
    rows = [{"entity_id": e["entity_id"], "state": "on", "attributes": {"entity_id": []}
             if e["entity_id"] == "light.hue" else {}} for e in entities]
    result = rooms.project_rooms(rows, registry)
    assert len(result) == 19 and result[-1]["label"] == "Zonder kamer" and not result[-1]["room_key"]
    assert {room["label"]: l["entity_id"] for room in result for l in room["lights"]} == {
        "Room 1": "light.a", "Room 2": "light.b", "Zonder kamer": "light.loose"}


@pytest.fixture
def board(tmp_path, monkeypatch):
    rows = [{"entity_id": f"light.a{i}", "state": "on", "attributes": {}} for i in range(20)]
    rows += [{"entity_id": "light.b", "state": "on", "attributes": {}},
             {"entity_id": "switch.a", "state": "on", "attributes": {}}]
    reg = {"areas": {"a": "A", "b": "B"}, "lights": {r["entity_id"]: r["entity_id"][6] for r in rows}}
    monkeypatch.setattr(rooms, "room_registry", lambda *a, **k: reg)
    monkeypatch.setattr(wall, "wall_guest", lambda svc, state: state.get("guest", False))
    (tmp_path / "home-assistant-token").write_text("fake")
    cfg = {"url": "http://fixture.invalid", "enabled": True, "allow_effects": True}
    state = {"modules": {"smart_home": cfg}}
    posts = []
    opts = {}

    def request(url, token, method, path, **kwargs):
        if method == "POST":
            posts.append((path, kwargs["body"]["entity_id"]))
            if opts.get("fail"):
                raise TimeoutError
            for r in rows:
                if r["entity_id"] in posts[-1][1] and r["entity_id"] != opts.get("skip"):
                    r["state"] = "off"
        return 200, {}, json.dumps(rows).encode()

    def snapshot(*, board_slug=None):
        return wall.build_wall_dashboard_snapshot(store=wall.WallDashboardStore(tmp_path / "wall.json"),
            family_board={}, ha_requester=lambda *a: (200, json.dumps(rows).encode()),
            lighting_registry=lambda: reg, allow_effects=True)

    svc = SimpleNamespace(_load_state=lambda: state, _secrets_dir=lambda: tmp_path,
        wall_dashboard_snapshot=snapshot, dry_run_apply=False)
    key = snapshot()["home_assistant"]["rooms"][0]["room_key"]
    payload = {"room_key": key, "desired": "off"}
    return lambda: wall.change_wall_control(svc, payload, request, ApplianceSetupError), rows, posts, opts, payload, state, reg


@pytest.mark.parametrize("reason", ["ok", "offline", "skip"])
def test_room_verifies_all_members_without_touching_other_rooms(board, reason):
    send, rows, posts, opts, *_ = board
    if reason == "offline":
        rows[10]["state"] = "unavailable"
    if reason == "skip":
        opts["skip"] = "light.a17"
    result = send()
    assert result["verified"] == (reason == "ok")
    assert len(posts) == 1 and posts[0][0] == "/api/services/light/turn_off"
    assert set(posts[0][1]) == {f"light.a{i}" for i in range(20) if reason != "offline" or i != 10}
    assert rows[-1]["state"] == rows[-2]["state"] == "on"


@pytest.mark.parametrize("reason", ["stale", "guest", "disabled", "injected", "timeout"])
def test_no_broadening_or_repeat(board, reason):
    send, rows, posts, opts, payload, state, reg = board
    if reason == "stale":
        reg["lights"]["light.b"] = "a"
    if reason == "guest":
        state["guest"] = True
    if reason == "disabled":
        state["modules"]["smart_home"]["allow_effects"] = False
    if reason == "injected":
        payload["entity_id"] = "light.b"
    if reason == "timeout":
        opts["fail"] = True
    with pytest.raises(ApplianceSetupError):
        send()
    assert len(posts) == int(reason == "timeout")


def test_room_widget_keeps_other_board_code_and_uses_server_membership():
    assert "EVA_WALL_FAMILY_BOARD" not in WALL_DASHBOARD_HTML
    assert "room_key: room.room_key" in WALL_DASHBOARD_HTML
    assert "Losse lampen" in WALL_DASHBOARD_HTML
