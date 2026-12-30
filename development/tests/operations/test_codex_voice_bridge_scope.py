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
from tests.operations import test_voice_core_session

voice_call = test_voice_core_session.call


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


def test_paired_dialogue_has_one_character_and_only_final_handoff_authority(tmp_path, monkeypatch):
    from tests.api.test_appliance_wizard import _paired_client, _service

    svc = _service(tmp_path)
    hub = svc._realtime_hub
    monkeypatch.setattr(svc, "_find_realtime_api_key", lambda name: None)
    monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_args: ("fixture", "fixture"))
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", lambda: pytest.fail("private prompt"))
    monkeypatch.setattr(voice, "_read_voice_json_mtime_cached", lambda path: {"humour_style": "droog_gevat"})
    monkeypatch.setattr("eva.operations.local_voice_preview.warm", lambda: pytest.fail("unnecessary GPU"))
    handler = Mock(return_value="Testantwoord")
    monkeypatch.setattr(svc, "_execute_codex_voice_delegation", handler)
    calls = []

    def negotiate(**kw):
        calls.append(kw)
        media = kw["media"]
        sid = "rt_cdx_test" + str(len(calls))
        return {"session_id": sid, "backend": "chatgpt_codex_webrtc", "protocol": "codex_v3",
                **hub._register_media(sid, None, kw["client_id"], media)}

    monkeypatch.setattr(hub, "_negotiate_codex_oauth_webrtc", negotiate)
    client = _paired_client(svc)
    path = "/internal/v1/appliance/living/realtime/"
    offer = dict(offer_sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n",
                 for_live_call=True, direct_dialogue=True, client_id="screen", local_preview=True)
    try:
        data = client.post(path+"core/webrtc", json=offer).json()
        assert data["direct_dialogue"] and not data.get("prepare_audio")
        assert "droge humor" in calls[0]["initial_items"][0]["text"]
        assert "geheugen" in calls[0]["instructions"] and "Je bent Eva" in calls[0]["instructions"]
        assert "ELKE" not in calls[0]["instructions"]
        body = dict(session_id=data["session_id"], turn_token=data["turn_token"])
        passive = client.post(path+"core/webrtc", json={**offer, **body, "for_live_call": False,
                                                       "media": "render"}).json()
        assert not passive.get("direct_dialogue") and not passive.get("turn_token")
        assert "verbatim" in calls[1]["instructions"]
        request = dict(body, turn_id="u1", transcript="Lees mijn laatste mail.")
        assert client.post(path+"turn", json=request).json()["text"] == "Testantwoord"
        assert client.post(path+"turn", json=request).status_code == 409
        handler.assert_called_once_with(request["transcript"])
        # The wall requests a file only for a newly negotiated, bound live turn.
        from eva.operations import display_speech
        monkeypatch.setattr(display_speech, "configured", lambda: True)
        render = Mock(return_value="UklG")
        monkeypatch.setattr(display_speech, "_render", render)
        read = dict(body, speech_for="u1", text="Testantwoord")
        assert client.post(path+"turn", json=read).status_code == 409
        state = svc._load_state()
        monkeypatch.setattr(svc, "_load_state", lambda: {**state, "main_display": {
            "enabled": True, "room": "proefkamer", "camera_snapshot_url": "private-marker"}})
        cfg = dict(offer, bind_speaker_turn=True, display_audio=True, room="verkeerde kamer")
        data = client.post(path+"core/webrtc", json=cfg).json()
        assert data["display_audio"]
        for cue in [calls[-1]["instructions"], calls[-1]["initial_items"][0]["text"]]:
            assert "proefkamer" in cue and "schermvullend" in cue
            assert "private-marker" not in cue and "verkeerde kamer" not in cue
        assert "proefkamer" not in calls[0]["instructions"]
        auth = dict(session_id=data["session_id"], turn_token=data["turn_token"])
        read.update(auth)
        assert client.post(path+"turn", json=read).status_code == 409
        assert client.post(path+"turn", json={**request, **auth}).json()["text"] == "Testantwoord"
        for change in (dict(text="Andere tekst"), dict(speech_for="u2"), dict(turn_token="wrong")):
            assert client.post(path+"turn", json={**read, **change}).status_code == 409
        render.assert_not_called()
        response = client.post(path+"turn", json=read)
        assert response.json() == {"turn_id": "u1", "wav": "UklG"}
        assert "no-store" in response.headers["cache-control"]
        assert client.post(path+"turn", json=read).status_code == 409
        assert handler.call_count == 2 and render.call_count == 1
    finally:
        hub.close_all()
        client.close()


def test_unused_previous_speaker_cannot_authorize_guest_handoff(voice_call, monkeypatch):
    from eva.operations import voice_speaker_routing as routing
    from eva.operations.voice_core_session import microphone
    import time

    service, request, _ = voice_call
    service._record_active_voice_client = lambda _: None
    original, turns = microphone(service._realtime_hub, request)
    turns.bind_speaker_turn = True
    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", .01)
    match = {"status": "household_voice_candidate", "member_id": "owner"}
    assert routing.record_live_speaker_match(service, match, started_at=time.monotonic(),
                                             client_id="screen", speaker_turn="input:previous")

    def check(text):
        call = voice.current_codex_voice_call()
        assert call and call.speaker_turn == "input:turn_1" and call.extensions is original.extensions
        sample = routing._sample_unavailable(service, "input", claim=True, speaker_turn=call.speaker_turn)
        assert isinstance(sample, str)
        stamp = time.monotonic()
        assert routing.record_live_speaker_match(service, match, started_at=stamp, client_id="screen",
                                                 speaker_turn=call.speaker_turn)
        assert routing._sample_unavailable(service, "input", claim=True, speaker_turn=call.speaker_turn) == stamp
        return "ok"

    service._execute_codex_voice_delegation = check
    assert submit_voice_turn(service, request)["text"] == "ok"


def test_requested_wall_document_requires_current_speaker_and_only_reads_heading(voice_call, monkeypatch):
    from eva.operations import voice_speaker_routing as routing
    from eva.operations.voice_core_session import microphone

    service, request, _ = voice_call
    original, turns = microphone(service._realtime_hub, request)
    turns.bind_speaker_turn = turns.server_audio = True
    service.private_pocket_handoff = None
    service._foreground_work = Mock()
    service._try_core_conversation_turn = Mock(return_value=("Dit is het plan.\n\n1. Eerst dit\n2. Dan dat", None))
    who = ["owner"]
    def execute(text):
        call = voice.current_codex_voice_call()
        assert call and call.show_on_wall
        def prepare(*args, **kwargs):
            assert kwargs["speaker_turn"] == call.speaker_turn
            return text, who[0], None
        return routing.live_codex_reply(service, call, text, prepare, timeout=1)
    service._execute_codex_voice_delegation = execute
    first = dict(request, show_on_wall=True, transcript="Laat het plan op het scherm zien")
    result = submit_voice_turn(service, first)
    assert result == {"turn_id":"turn_1","text":"Dit is het plan.","screen_text":"1. Eerst dit\n2. Dan dat"}
    assert "Wandscherm" in service._try_core_conversation_turn.call_args.args[0]
    who[0] = "guest"
    assert "screen_text" not in submit_voice_turn(service, dict(first, turn_id="second"))
    service._try_core_conversation_turn.assert_called_once()
    who[0] = "owner"
    service._try_core_conversation_turn.return_value = ("Het staat op het scherm.", None)
    refusal = submit_voice_turn(service, dict(first, turn_id="third"))
    from eva.application.direct_contact import after_unbound_turn
    assert after_unbound_turn(service._try_core_conversation_turn.call_args.args[0])
    assert "screen_text" not in refusal and "staat op" not in refusal["text"]
    service._try_core_conversation_turn.return_value = ("De bibliotheek sluit om vijf uur.", None)
    compact = submit_voice_turn(service, dict(first, turn_id="compact"))
    assert not after_unbound_turn(service._try_core_conversation_turn.call_args.args[0])
    assert compact["screen_text"] == "De bibliotheek sluit om vijf uur."
    assert compact["text"] != compact["screen_text"]
    for tid, status in (("ready", "De muziek speelt."), ("missing", "Ik zoek nog een geschikte bediening.")):
        service._try_core_conversation_turn.return_value = (status + " [[eva.speech-only]]", None)
        spoken = submit_voice_turn(service, dict(first, turn_id=tid, transcript="Start de muziek op dit scherm"))
        assert spoken == {"turn_id": tid, "text": status}
        assert "[[eva.speech-only]]" in service._try_core_conversation_turn.call_args.args[0]
    service._try_core_conversation_turn.return_value = ("Het staat op het scherm. [[eva.speech-only]]", None)
    blocked = submit_voice_turn(service, dict(first, turn_id="unsupported"))
    assert "screen_text" not in blocked and "staat op" not in blocked["text"]


def test_wall_calendar_can_select_a_future_week_and_keeps_real_today(tmp_path):
    import json
    from datetime import datetime
    from eva.operations.wall_dashboard import WallDashboardStore, build_wall_dashboard_snapshot
    store = WallDashboardStore(tmp_path / "calendar.json")
    def fetch(method, path, timeout):
        assert method == "GET"
        if path == "/api/states":
            return 200, json.dumps([{"entity_id":"calendar.shared","attributes":{"friendly_name":"Shared"}}]).encode()
        assert path.startswith("/api/calendars/calendar.shared?") and "2028-04-06" in path
        return 200, json.dumps([{"summary":"Week away","start":{"date":"2028-04-05"},
                                "end":{"date":"2028-04-12"}}]).encode()
    result = build_wall_dashboard_snapshot(store=store, family_board={}, ha_requester=fetch,
        now_local=datetime(2026,1,1), calendar_from="2028-04-07", family_calendar_entity="calendar.shared")
    assert result["calendar_from"] == "2028-04-07" and result["today"] == "2026-01-01"
    assert result["events"][0]["end_exclusive"] == "2028-04-12"


def test_silent_or_malformed_preview_cannot_warm_gpu(monkeypatch):
    import base64

    from eva.operations import local_voice_preview as local

    monkeypatch.setattr(local, "_PROCESS", None)
    monkeypatch.setattr(local, "warm", lambda: pytest.fail("invalid preview started GPU"))
    for data in ("!" * 24000, base64.b64encode(bytes(16000)).decode()):
        assert local.recognize(data) is None
