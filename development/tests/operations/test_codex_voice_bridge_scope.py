"""Synthetic tests for the per-worker bridge; no real media or external effects."""

import http.client
import json
from queue import SimpleQueue
from threading import Event, Thread
from urllib.parse import urlsplit
from unittest.mock import Mock

import pytest

from eva.operations import appliance_realtime_voice as voice
from eva.operations.voice_core_session import InactiveTurn, submit_voice_turn
from tests.operations.test_voice_core_session import call as voice_call


def _post(bridge, secret):
    endpoint = urlsplit(bridge.ensure_started())
    connection = http.client.HTTPConnection(
        endpoint.hostname or "127.0.0.1", endpoint.port, timeout=5,
    )
    try:
        connection.request(
            "POST", "/v1/responses", json.dumps({"input": [{"role": "user", "content": "Hallo"}]}),
            {"Content-Type": "application/json", "X-Eva-Voice-Bridge": secret},
        )
        result = connection.getresponse()
        return result.status, result.read().decode()
    finally:
        connection.close()


def _close_server(bridge):
    if (server := bridge._server) is not None:
        server.shutdown()
        server.server_close()


def test_standby_active_and_stopped_workers_have_distinct_transport_scopes():
    seen = []

    def handle(text):
        call = voice.current_codex_voice_call()
        assert call is not None
        call.check_live()
        seen.append((call.session_id, text))
        return f"Ontvangen voor {call.session_id}"

    bridge = voice._LoopbackEvaVoiceBridge(handle)
    a, b = bridge.new_worker(), bridge.new_worker()
    alive = True
    try:
        config_a, config_b = bridge.config_toml_text(a), bridge.config_toml_text(b)
        assert a.secret in config_a and b.secret not in config_a
        assert b.secret in config_b and a.secret not in config_b
        assert _post(bridge, a.secret)[0] == 401
        a.activate("alpha", is_worker_alive=lambda: alive, lifetime_seconds=60)
        b.activate("beta", is_worker_alive=lambda: True, lifetime_seconds=60)
        assert "Ontvangen voor alpha" in _post(bridge, a.secret)[1]
        assert "Ontvangen voor beta" in _post(bridge, b.secret)[1]
        alive = False
        assert _post(bridge, a.secret)[0] == 401
        b.revoke()
        assert _post(bridge, b.secret)[0] == 401
        with pytest.raises(RuntimeError, match="another call"):
            b.activate("later", is_worker_alive=lambda: True, lifetime_seconds=60)
        assert seen == [("alpha", "Hallo"), ("beta", "Hallo")]
        assert voice.current_codex_voice_call() is None
    finally:
        a.revoke()
        b.revoke()
        _close_server(bridge)


def test_revocation_disallows_inflight_check_and_discards_late_success():
    entered, continue_work = Event(), Event()
    outcome = []
    observed = []

    def handle(_text):
        call = voice.current_codex_voice_call()
        assert call is not None
        entered.set()
        assert continue_work.wait(3)
        with pytest.raises(RuntimeError, match="no longer live"):
            call.check_live()
        observed.append(call.session_id)
        return "Oud antwoord lek"

    bridge = voice._LoopbackEvaVoiceBridge(handle)
    lease = bridge.new_worker()
    lease.activate("only", is_worker_alive=lambda: True, lifetime_seconds=60)
    requester = Thread(target=lambda: outcome.append(_post(bridge, lease.secret)))
    requester.start()
    try:
        assert entered.wait(3)
        lease.revoke()
        continue_work.set()
        requester.join(4)
        assert observed == ["only"]
        assert outcome[0][0] == 200
        assert "Oud antwoord lek" not in outcome[0][1]
        assert "Ik kan niet bevestigen" in outcome[0][1]
    finally:
        continue_work.set()
        requester.join(4)
        _close_server(bridge)


def test_negotiation_activates_only_on_sdp_and_hub_stop_revokes(monkeypatch, tmp_path):
    hub = voice.RealtimeVoiceHub(runtime_root=tmp_path, delegated_turn_handler=lambda text: text)
    bridge = hub._delegation_bridge
    assert bridge is not None
    lease = bridge.new_worker()
    disabled_at_start = []

    class Process:
        def poll(self):
            return None

    class Temporary:
        def cleanup(self):
            pass

    class Worker:
        def __init__(self):
            self.bridge_lease = lease
            self.proc = Process()
            self.temp_dir = Temporary()

        seq = 0
        thread_id = "fixture-thread"
        inbox: SimpleQueue = SimpleQueue()

        def set_capturing(self, _enabled):
            pass

        def send_obj(self, _msg):
            disabled_at_start.append(bridge._current_call(lease.secret) is None)
            self.inbox.put({
                "method": "thread/realtime/sdp",
                "params": {"threadId": self.thread_id, "sdp": "v=0"},
            })

        def wait_for_rpc_id(self, *_args, **_kwargs):
            return {}

        def close(self):
            lease.revoke()

    worker = Worker()
    monkeypatch.setattr(voice, "_terminate_process_tree", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_args: ("fixture", "fixture"))
    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", lambda **_kwargs: worker)
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    monkeypatch.setattr(hub, "warm_standby_async", lambda *_args, **_kwargs: None)
    try:
        admitted = hub._negotiate_codex_oauth_webrtc(
            offer_sdp="v=0", requested_model="gpt-realtime-2.1", voice="juniper",
            instructions="", session_update_payload=None, codex_lease_path=tmp_path / "synthetic",
        )
        assert disabled_at_start == [True]
        active = bridge._current_call(lease.secret)
        assert active is not None and active.session_id == admitted["session_id"]
        hub.stop_session(admitted["session_id"])
        assert bridge._current_call(lease.secret) is None
        with pytest.raises(RuntimeError, match="no longer live"):
            active.check_live()
    finally:
        hub.close_all()


def test_audio_hint_never_submits_a_turn_or_returns_transcript(voice_call, monkeypatch):
    from eva.operations import local_voice_preview
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = voice_call
    payload = {**request, "pcm": "synthetic"}
    recognize = Mock(side_effect=["Lees mijn mail", "Hoeveel is 12 plus 5?"])
    monkeypatch.setattr(local_voice_preview, "recognize", recognize)
    with pytest.raises(InactiveTurn):
        prepare_voice_audio(service, payload)
    _, turns = microphone(service._realtime_hub, payload)
    turns.local = True
    for change in ({"turn_token": "wrong"}, {"pcm": "a" * 171001}, {"turn_id": "!!!"}):
        with pytest.raises(InactiveTurn):
            prepare_voice_audio(service, {**payload, **change})
    recognize.assert_not_called()
    assert prepare_voice_audio(service, payload) == {"turn_id": "turn_1", "text": None}
    assert prepare_voice_audio(service, payload)["text"] == "Dat is 17."
    with pytest.raises(InactiveTurn):
        prepare_voice_audio(service, payload)
    handler.assert_not_called()
    submit_voice_turn(service, request)
    handler.assert_called_once_with(request["transcript"])
    with pytest.raises(InactiveTurn):
        prepare_voice_audio(service, payload)
    assert recognize.call_count == 2


def test_missing_optional_preview_dependency_keeps_existing_voice_path(monkeypatch, tmp_path):
    from eva.operations import local_voice_preview as local

    (tmp_path / "model.bin").touch()
    monkeypatch.setenv("EVA_LOCAL_VOICE_PREVIEW", str(tmp_path))
    monkeypatch.setattr(local.util, "find_spec", lambda name: None)
    assert local.warm() is False
    assert local._PROCESS is None


def test_gpu_busy_or_missing_means_no_queue(monkeypatch, tmp_path):
    from eva.operations import local_voice_preview as local

    monkeypatch.setenv("EVA_LOCAL_VOICE_PREVIEW", str(tmp_path))
    assert local.warm() is False
    monkeypatch.setattr(local, "_free_gpu", lambda: False)
    monkeypatch.setattr(local, "_RETRY", 0)
    local._start(str(tmp_path))
    assert local._PROCESS is None
    with local._GATE:
        assert local.recognize("a" * 24000) is None
