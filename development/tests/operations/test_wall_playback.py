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


def test_public_title_requires_unique_verified_video_and_player(tmp_path, monkeypatch):
    from eva.operations import wall_youtube as yt

    hub = SimpleNamespace(runtime_root=tmp_path)
    player.register(tmp_path, A)
    titles = {"abcdefghijk": "Proef: één!", "12345678901": "Proef twee"}
    seen = []

    def get(client, endpoint, **params):
        seen.append(endpoint)
        if endpoint == "https://en.wikipedia.org/w/api.php":
            assert params["gsrsearch"] == "proef één"
            urls = ["https://www.youtube.com/watch?v=" + k + "&si=fixture" for k in titles]
            return {"query": {"pages": [{"index": 1, "extlinks": [{"url": link} for link in [
                "https://invalid.test/watch?v=abcdefghijk", *urls, urls[0]]]}]}}
        assert endpoint == "https://www.youtube.com/oembed"
        key = params["url"].split("=")[1]
        return {"type": "video", "title": titles[key], "author_name": "A" if key == "abcdefghijk" else "B"}

    monkeypatch.setattr(yt, "_get", get)
    assert player.playback(hub, "play", "Proef één")["status"] == "review_required"
    assert player.playback(hub, "play", "Proef één", public_review="")["status"] == "review_required"
    for invalid in ("youtube:bad", "https://youtube.com.invalid/watch?v=abcdefghijk",
                    "https://youtube.com/watch?v=abcdefghijk&v=12345678901", "Mijn wachtwoord", "x@example.org"):
        assert not player.playback(hub, "play", invalid, public_review="public_unlinked")["ok"]
    assert seen == []
    titles["12345678901"] = "Proef één"
    duplicate = player.playback(hub, "play", "Proef: één", public_review="public_unlinked")
    assert duplicate["status"] == "ambiguous_video" and duplicate["channels"] == ["A", "B"]
    assert not player.get_active_wall_overlay(tmp_path) and len(seen) == 3
    for query in ("Proef één A", "Proef één van A", "A Proef één"):
        assert yt.resolve_title(query, known_clip=REF[8:], public_review="public_unlinked")["ok"]
    assert yt.resolve_title("Proef één B", known_clip=REF[8:], public_review="public_unlinked")["status"] == "title_mismatch"
    titles["12345678901"] = "Proef twee"

    def receipt(_):
        ov = player.get_active_wall_overlay(tmp_path)
        assert ov and ov["media_ref"] == REF and ov["muted"]
        assert player.record(tmp_path, A, ov["overlay_id"], "blocked")

    monkeypatch.setattr(player.time, "sleep", receipt)
    result = player.playback(hub, "play_muted", "PROEF: ÉÉN", public_review="public_unlinked")
    assert result["title"] == "Proef: één!" and result["status"] == "blocked" and not result["playing"]


def test_searched_link_uses_original_title_and_only_one_clip(tmp_path, monkeypatch):
    from eva.operations import wall_youtube as yt
    from eva.operations.mcp_plugins.family_and_memory import FamilyAndMemoryMixin

    def parse(args, autonomous):
        assert autonomous and args["params_json"] == '{"url": "https://youtu.be/abcdefghijk"}'
        return {"ok": True, "output": {"clip": REF[8:]}}

    hub = FamilyAndMemoryMixin()
    monkeypatch.setattr(hub, "runtime_root", tmp_path, raising=False)
    monkeypatch.setattr(hub, "handle_capability_tool", parse, raising=False)
    player.register(tmp_path, A)
    monkeypatch.setattr(yt, "_candidates", lambda *_: [])
    assert player.playback(hub, "play", "Andere titel", public_review="public_unlinked")["status"] == "title_unconfirmed"

    def get(client, endpoint, **params):
        assert endpoint == "https://www.youtube.com/oembed"
        assert params["url"] == "https://www.youtube.com/watch?v=abcdefghijk"
        return {"type": "video", "title": "Exacte titel", "author_name": "Voorbeeld"}

    monkeypatch.setattr(yt, "_get", get)
    url = "https://www.youtube.com/watch?si=fixture&v=abcdefghijk&list=fixture&t=2"
    assert player.playback(hub, "play", url, title="Andere titel", public_review="public_unlinked")["status"] == "title_mismatch"
    assert not player.get_active_wall_overlay(tmp_path)

    def receipt(_):
        ov = player.get_active_wall_overlay(tmp_path)
        assert ov and ov["media_ref"] == REF and not ov["muted"]
        assert player.record(tmp_path, A, ov["overlay_id"], "playing")

    monkeypatch.setattr(player.time, "sleep", receipt)
    args = {"actie": "play", "entity_id": url, "titel": "Exacte titel"}
    assert hub.handle_wall_dashboard_tool(args)["status"] == "review_required"
    result = hub.handle_wall_dashboard_tool({**args, "public_review": "public_unlinked"})
    assert result["playing"] and result["title"] == "Exacte titel"
