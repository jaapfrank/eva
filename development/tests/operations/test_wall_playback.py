"""Fictional players only. Never send a video to a household in the test suite."""
from types import SimpleNamespace

from eva.operations import wall_playback as player
from eva.operations.mcp_plugins.discovery import search_tools

A = "screen:" + "a" * 32
B = "screen:" + "b" * 32
REF = "youtube:abcdefghijk"


def test_youtube_discoverable_and_no_fanout(tmp_path):
    hub = SimpleNamespace(runtime_root=tmp_path)
    assert "beheer_wandscherm" in {r["name"] for r in search_tools("YouTube")}
    assert player.playback(hub, "play", REF)["status"] == "no_player"
    player.register(tmp_path, A)
    player.register(tmp_path, B)
    assert player.playback(hub, "play", REF)["status"] == "ambiguous_display"
    assert not player.get_active_wall_overlay(tmp_path)


def test_play_requires_own_receipt_and_reuses_clips(tmp_path, monkeypatch):
    def run(args, autonomous):
        assert autonomous and args["action"] == "run" and args["capability_id"] == "youtube_wall"
        return {"ok": True, "output": {"clip": REF[8:]}}
    hub = SimpleNamespace(runtime_root=tmp_path, handle_capability_tool=run)
    player.register(tmp_path, A)
    def answer(_):
        ov = player.get_active_wall_overlay(tmp_path)
        assert ov is not None
        assert ov["media_ref"] == REF and ov["muted"] and ov["source"] == A
        key = ov["overlay_id"]
        assert not player.record(tmp_path, B, key, "playing")
        assert not player.record(tmp_path, A, "ovl_aaaaaa", "playing")
        assert not player.record(tmp_path, A, key, "success")
        assert player.playback(hub, "playback", "")["playing"] is False
        assert player.record(tmp_path, A, key, "playing")
    monkeypatch.setattr(player.time, "sleep", answer)
    assert player.playback(hub, "play_muted", "https://youtu.be/abcdefghijk")["playing"]
    active = player.get_active_wall_overlay(tmp_path)
    assert active is not None
    key = active["overlay_id"]
    assert player.playback(hub, "play_muted", REF)["playing"]
    assert (player.get_active_wall_overlay(tmp_path) or {})["overlay_id"] == key
    assert player.playback(hub, "play", "youtube:../../etc")["status"] == "invalid_video"
    for state in ("blocked", "paused", "error-101", "ended"):
        assert player.record(tmp_path, A, key, state)
        result = player.playback(hub, "playback", "")
        assert result["status"] == state and not result["playing"]


def test_other_display_cannot_receive_an_unregistered_screens_request(tmp_path):
    hub = SimpleNamespace(runtime_root=tmp_path)
    player.register(tmp_path, B)
    with player.requested_screen(tmp_path, A):
        assert player.playback(hub, "play", REF)["status"] == "no_player"
    assert not player.get_active_wall_overlay(tmp_path)
    player.show_wall_overlay(tmp_path, kind="media", source=A, media_ref=REF)
    assert player.playback(hub, "playback", "")["status"] == "idle"
