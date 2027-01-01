"""A wake hit may start verification. It cannot grant a speaker, open a call or run speech recognition."""

from __future__ import annotations

import base64
import threading
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from eva.operations.voice_speaker_routing import (
    bind_live_call_client,
    clear_live_speaker_match,
    voice_session_snapshot,
)
from tests.api.test_appliance_wizard import _paired_client, _service


LOCAL = "/internal/v1/appliance/living/local-wake"
SERVER = "/internal/v1/appliance/living/wake-check"
CLIENT = "display_demo"


def _clip(nbytes=32_000):
    return {"client_id": CLIENT, "audio_pcm_b64": base64.b64encode(bytes(nbytes)).decode("ascii")}


@pytest.fixture
def display(tmp_path):
    service = _service(tmp_path)
    with _paired_client(service) as client:
        service._wake_daemon = Mock()
        service._realtime_hub = Mock()
        service.dry_run_apply = False
        yield client, service


def test_wall_standby_uses_the_selected_transport_only(display, monkeypatch):
    _, service = display
    local = Mock()
    monkeypatch.setattr("eva.operations.display_speech.configured", lambda: True)
    monkeypatch.setattr("eva.operations.wall_task_audio.warm", local)
    config: dict[str, object] = {"model": "gemini-live-1"}
    service._load_state = Mock(return_value={"realtime_voice": config})
    service.codex_auth_file.parent.mkdir(parents=True, exist_ok=True)
    service.codex_auth_file.touch()
    service.prepare_voice_standby()
    service._find_realtime_api_key = Mock(return_value="fixture-direct")
    config.update(model="gpt-realtime-2.1", allow_paid_audio_api=True)
    service.prepare_voice_standby()
    config.clear()
    service.dry_run_apply = True
    service.prepare_voice_standby()
    service._realtime_hub.warm_standby_async.assert_not_called()
    local.assert_not_called()
    service.dry_run_apply = False
    service.prepare_voice_standby()
    service._realtime_hub.warm_standby_async.assert_called_once()
    local.assert_called_once_with(service)
    monkeypatch.setattr("eva.operations.display_speech.configured", lambda: False)
    service.prepare_voice_standby()
    local.assert_called_once_with(service)


@pytest.mark.parametrize("configured", [None, " ", " eva-local-keyless-endpoint "])
def test_paid_opt_in_without_direct_transport_still_prepares_local_worker(display, configured):
    _, service = display
    service._load_state = Mock(return_value={"realtime_voice": {
        "model": "gpt-realtime-2.1", "allow_paid_audio_api": True,
    }})
    service.codex_auth_file.parent.mkdir(parents=True, exist_ok=True)
    service.codex_auth_file.touch()
    service._find_realtime_api_key = Mock(return_value=configured)
    service.prepare_voice_standby()
    service._realtime_hub.warm_standby_async.assert_called_once()
    service._realtime_hub.negotiate_openai_or_codex_webrtc.assert_not_called()


def test_standby_is_paired_and_cannot_start_a_call_or_change_speaker(display):
    client, service = display
    path = "/internal/v1/appliance/living/realtime/standby"
    with TestClient(client.app, client=("127.0.0.1", 50100)) as unpaired:
        assert unpaired.post(path).status_code == 401
    for headers in ({"origin": "https://other.invalid"}, {"origin": ""}, {"sec-fetch-site": "cross-site"}):
        assert client.post(path, headers=headers).status_code == 403
    service._realtime_hub.warm_standby_async.assert_not_called()
    service.codex_auth_file.parent.mkdir(parents=True, exist_ok=True)
    service.codex_auth_file.write_text("{}")
    assert client.post(path).status_code == 200
    service._realtime_hub.warm_standby_async.assert_called_once()
    service._realtime_hub.negotiate_openai_or_codex_webrtc.assert_not_called()
    assert not service._get_active_voice_client()


def test_local_wake_only_verifies_on_server_without_waiting_for_identity(display, capsys):
    client, service = display
    started, release = threading.Event(), threading.Event()

    def observe(pcm):
        started.set()
        if release.wait(timeout=3):
            return {"status": "household_voice_candidate", "member_id": "owner-test",
                    "display_name": "Testnaam", "similarity_pct": 96}

    service._observe_speaker_pcm_if_valid = Mock(side_effect=observe)
    service.codex_auth_file.parent.mkdir(parents=True, exist_ok=True)
    service.codex_auth_file.write_text("{}")
    try:
        response = client.post(LOCAL, json=_clip(64_000))
        assert response.status_code == 200 and response.json() == {"ok": True}
        assert "no-store" in response.headers["cache-control"]
        assert started.wait(timeout=1)
        pending = service._voice_check_inflight
        assert pending is not None and not pending.is_set()
        assert service._get_active_voice_client() == CLIENT
        assert service._observe_speaker_pcm_if_valid.call_args.args == (_clip(64_000)["audio_pcm_b64"],)
        assert not service._wake_daemon.mock_calls
        service._realtime_hub.warm_standby_async.assert_called_once_with(
            service.runtime_root / "model-lease" / "auth.json", service.codex_auth_file, target_count=1)
        service._realtime_hub.negotiate_openai_or_codex_webrtc.assert_not_called()
        assert not getattr(service, "_voice_call_client_bindings", {})
        assert voice_session_snapshot(service, {}, CLIENT)["household"]["guest_mode_active"]
        bind_live_call_client(service, session_id="call", client_id=CLIENT)
    finally:
        release.set()
    assert pending.wait(timeout=2)
    assert service._latest_live_speaker_match[1]["client_id"] == CLIENT
    assert voice_session_snapshot(service, {}, "display_other")["household"]["guest_mode_active"]
    clear_live_speaker_match(service, session_id="call")
    assert service._latest_live_speaker_match is None
    logs = capsys.readouterr()
    assert "Testnaam" not in logs.out + logs.err
    assert _clip(6400)["audio_pcm_b64"][:64] not in logs.out + logs.err


def test_local_wake_requires_paired_same_origin_lan(display):
    client, service = display
    service.start_wake_handoff = Mock()
    lan = ("127.0.0.1", 50100)
    with TestClient(client.app, client=lan) as unpaired:
        assert unpaired.post(LOCAL, json=_clip()).status_code == 401
    with TestClient(client.app, client=("203.0.113.1", 50100), cookies=dict(client.cookies)) as remote:
        assert remote.post(LOCAL, json=_clip()).status_code == 403
    for headers in ({"origin": "https://other.invalid"}, {"origin": ""}, {"sec-fetch-site": "cross-site"}):
        assert client.post(LOCAL, headers=headers, json=_clip()).status_code == 403
    service.start_wake_handoff.assert_not_called()


def test_local_wake_rejects_malformed_or_privileged_input_before_work(display):
    client, service = display
    service.start_wake_handoff = Mock()
    for data in (
        {}, [], _clip(6398), _clip(6401), _clip(64002),
        *(_clip() | {"client_id": value} for value in ("display_", "pocket_x", "display_a/b", "display_" + "x"*57, [])),
        *(_clip() | {"audio_pcm_b64": value} for value in ("!", None, 42, "😶")),
        _clip() | {"speaker_match": {"member_id": "owner-test"}},
        _clip() | {"session_id": "call"},
    ):
        res = client.post(LOCAL, json=data)
        assert res.status_code == 400
        assert "owner-test" not in res.text
    assert client.post(LOCAL, content=b"{}").status_code == 415
    headers = {"content-type": "application/json"}
    for raw in (b"\xff", b"[" * 2000, b"{"):
        assert client.post(LOCAL, content=raw, headers=headers).status_code == 400
    assert client.post(LOCAL, content=iter((b" " * 48000, b" " * 48000)), headers=headers).status_code == 413
    service.start_wake_handoff.assert_not_called()


def test_existing_detector_only_shares_handoff_on_hit(display):
    client, service = display
    service.start_wake_handoff = Mock(return_value={"ok": True})
    for hit in (False, True):
        service._wake_daemon.check_pcm16_b64.return_value = {"detected": hit}
        res = client.post(SERVER, json=_clip() | {"prefix": True})
        assert res.status_code == 200 and res.json() == {"detected": hit}
        assert service._wake_daemon.check_pcm16_b64.call_args.kwargs["prefix"] is True
        assert service.start_wake_handoff.call_count == int(hit)
    service.start_wake_handoff.assert_called_once_with(_clip()["audio_pcm_b64"], client_id=CLIENT)


def test_dry_run_does_not_read_biometrics_or_warm_workers(display):
    client, service = display
    service.dry_run_apply = True
    service._observe_speaker_pcm_if_valid = Mock()
    assert client.post(LOCAL, json=_clip(6400)).json() == {"ok": True}
    service._observe_speaker_pcm_if_valid.assert_not_called()
    assert not service._realtime_hub.mock_calls


def test_wall_local_handoff_status_only_accepts_boolean_flags():
    from eva.adapters.api.appliance_wizard import _wall_call_health

    status = {"reason": "idle", "local_wake": True, "opening_sent": False}
    assert _wall_call_health(status) == "reason=idle local_wake=1 opening_sent=0"
    assert _wall_call_health(dict(reason="manual", onset_ms=810)) == "reason=manual onset_ms=810"
    assert _wall_call_health(dict(reason="manual", onset_ms="private", uplink_ms=-1, first_onset_ms=True)) == "reason=manual"
    assert _wall_call_health(dict(reason="manual", first_onset_ms=2000, first_uplink_ms=920, uplink_ms=80)) == (
        "reason=manual uplink_ms=80 first_onset_ms=2000 first_uplink_ms=920")
    assert _wall_call_health(dict(reason="idle", handoffs=2, no_final=1, submitted=1,
                                  core_replies=1, played_replies=0, transcript="private")) == (
        "reason=idle handoffs=2 no_final=1 submitted=1 core_replies=1 played_replies=0"
    )
    assert _wall_call_health(dict(reason="idle", submitted=True, no_final="private")) == "reason=idle"
    assert _wall_call_health(dict(reason="idle", user_turn=True, early_reply=False)) == "reason=idle user_turn=1 early_reply=0"
    assert _wall_call_health(dict(reason="idle", user_turn="private", early_reply=1)) == "reason=idle"
    assert _wall_call_health(dict(status, opening_sent="private", local_wake=1)) == "reason=idle"


def test_paired_snapshot_reports_local_detector_once_without_client_data(display, capsys):
    client, service = display
    service.wall_dashboard_snapshot = Mock(return_value={})
    path = "/internal/v1/appliance/wall-dashboard/snapshot"
    flag = {"X-Eva-Wall-Wake": "capture-default"}
    agent = {"User-Agent": "EvaUnifiDisplay/2.3.1 example-private"}
    marker = "Eva UniFi local wake capture-default ready with input"
    assert client.get(path, headers=flag).status_code == 200
    assert client.get(path, headers=agent).status_code == 200
    assert marker not in capsys.readouterr().out
    for _ in range(2):
        assert client.get(path, headers={**agent, **flag}).status_code == 200
    report = capsys.readouterr().out
    assert report.count(marker) == 1
    assert "example-private" not in report
    for mode in ("example-private", "capture-silent-worklet", "capture-silent-worklet", "android-audiorecord"):
        assert client.get(path, headers={**agent, "X-Eva-Wall-Wake": mode}).status_code == 200
    report = capsys.readouterr().out
    assert report.count("Eva UniFi local wake android-audiorecord ready with input") == 1
    assert report.count("Eva UniFi local wake capture-silent-worklet ready with input") == 1
    assert "example-private" not in report


def test_served_screens_share_worklet_first_capture_with_bounded_fallback(display):
    """#72. Keep older WebViews working. New capture must use the shared worklet."""
    import re

    client, _ = display
    asset = "/internal/v1/appliance/static/eva-voice.js"
    legacy = re.compile(r"\bcreateScriptProcessor\s*\(")
    # Upper bounds let the compatibility paths shrink without reintroducing them.
    for path, limit in (("/", 2), ("/?pocket=1", 2), ("/wand", 0), ("/?kiosk=1", 0)):
        page = client.get(path, follow_redirects=False)
        assert page.status_code == 200 and asset in page.text, path
        assert page.text.count("window.createEvaWakeSentinel(") == 1, path
        assert len(legacy.findall(page.text)) <= limit, path

    shared = client.get(asset)
    assert shared.status_code == 200
    assert len(legacy.findall(shared.text)) <= 3
    assert "new AudioWorkletNode(" in shared.text and "vad-worklet.js" in shared.text
    worklet = client.get("/internal/v1/appliance/static/vad-worklet.js")
    assert worklet.status_code == 200 and "registerProcessor(" in worklet.text
    assert not legacy.search(worklet.text)
