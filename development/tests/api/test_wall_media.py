"""Check the local dashboard boundary without cameras, accounts or microphones."""
import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from eva.adapters.api import wall_media as media
from eva.operations import wall_dashboard


def test_only_matching_https_shell_gets_packaged_bootstrap(tmp_path):
    for name in ("view", "overlay"):
        (tmp_path / f"eva-wall-{name}.js").write_bytes(name.encode())
    tag = sha256(b"templateviewoverlay").hexdigest()
    request = SimpleNamespace(headers={"user-agent": "EvaWall/" + tag},
                              url=SimpleNamespace(scheme="https"), query_params={})

    def page(body):
        return media.android_page(request, "template", body, tmp_path)

    assert "data-school" in page("/wall-dashboard/school.js")
    assert "data-school" not in page("normal")
    assert tag in page("normal")
    request.query_params["web"] = "1"
    assert page("normal") == "normal"
    request.query_params.clear()
    request.url.scheme = "http"
    assert page("normal") == "normal"
    request.url.scheme = "https"
    (tmp_path / "eva-wall-view.js").write_bytes(b"new")
    assert page("normal") == "normal"


def test_offer_has_one_receiving_video_and_no_destinations():
    video = "v=0\r\nm=video 9 RTP/AVP 96\r\na=recvonly\r\n"
    assert media._video_only(video)
    for extra in ("m=audio 9", "a=sendrecv", "a=candidate:1", "m=application 9"):
        assert not media._video_only(video + extra)
    exc = ValueError()
    assert media._DirectConnect("ws://localhost").process_redirect(exc) is exc


def test_signalling_only_returns_lan_candidates():
    async def signal(address):
        messages = iter([
            {"type": "auth_required"}, {"type": "auth_ok"},
            {"id": 1, "event": {"type": "answer", "answer":
                "m=video 9\r\na=candidate:1 1 udp 100 203.0.113.1 9000 typ host\r\n"}},
            {"id": 1, "event": {"type": "candidate", "candidate": {
                "candidate": f"candidate:2 1 udp 100 {address} 9000 typ host", "secret": "ignored"}}},
        ])

        async def recv():
            msg = next(messages, None)
            if msg is None:
                raise TimeoutError
            return json.dumps(msg)

        async def send(data):
            assert json.loads(data)["type"] in ("auth", "camera/webrtc/offer")

        return await media._signal(SimpleNamespace(send=send, recv=recv), "token", "camera.test", "video")

    result = asyncio.run(signal("192.168.10.1"))
    assert "203.0.113" not in result["answer"]
    assert list(result["candidates"][0]) == ["candidate"]
    with pytest.raises(ValueError):
        asyncio.run(signal("203.0.113.2"))


def test_revocation_closes_stream_and_hides_overlay(monkeypatch, tmp_path):
    ov = {"overlay_id": "id", "kind": "live_camera", "camera_entity_id": "camera.test"}
    monkeypatch.setattr(media, "get_active_wall_overlay", lambda root: ov)
    service = SimpleNamespace(_load_state=lambda: {})
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    assert media._active(tmp_path, service, "id") == "camera.test"
    with pytest.raises(HTTPException):
        media._active(tmp_path, service, "stale")

    def revoked(request):
        raise HTTPException(401)

    assert media.visible_overlay(tmp_path, service, revoked, None) is None
    closed = []

    async def stream():
        try:
            yield b"private"
        finally:
            closed.append(True)

    async def collect():
        return [part async for part in media.checked_stream(stream(), tmp_path, service, "id", revoked, None)]

    assert asyncio.run(collect()) == []
    assert closed == [True]
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: True)
    with pytest.raises(HTTPException):
        media._active(tmp_path, service, "id")
    assert media.visible_overlay(tmp_path, service, lambda _: None, None) is None
