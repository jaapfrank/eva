"""Synthetic session boundary, no live contact, recording or credentials."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.operations import appliance_realtime_voice as voice
from eva.operations.voice_core_session import InactiveTurn, submit_voice_turn
from eva.operations.voice_speaker_routing import bind_live_call_client


@pytest.fixture
def call(tmp_path, monkeypatch):
    service = SimpleNamespace()
    handler = Mock(return_value='Buiten is het zonnig.')
    hub = voice.RealtimeVoiceHub(tmp_path, delegated_turn_handler=handler)
    service._realtime_hub = hub
    service._execute_codex_voice_delegation = handler
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    fields = hub._register_media("input", None, "screen", "input")
    hub._register_media("render", None, "read_input", "render")
    bridge = hub._delegation_bridge
    assert bridge
    for session in hub._codex_sessions.values():
        assert session.bridge_lease
        assert bridge._current_call(session.bridge_lease.secret) is None
    bind_live_call_client(service, session_id="input", client_id="screen")
    request = dict(session_id="input", turn_token=fields["turn_token"],
                   turn_id="turn_1", transcript="Wat voor weer is het?")
    try:
        yield service, request, handler
    finally:
        hub.close_all()


def test_only_completed_input_can_use_core_once(call):
    service, request, handler = call

    def send(_):
        try:
            return submit_voice_turn(service, request)
        except InactiveTurn:
            return None

    with ThreadPoolExecutor(max_workers=4) as threads:
        assert [x for x in threads.map(send, range(8)) if x] == [
            {"turn_id": "turn_1", "text": handler.return_value}]
    handler.assert_called_once_with(request["transcript"])
    assert voice.current_codex_voice_call() is None
    service._realtime_hub.stop_session("input")
    assert not service._realtime_hub._codex_sessions
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, dict(request, turn_id="turn_2"))


@pytest.mark.parametrize("change", [{"session_id":"render"}, {"turn_token":"other"},
                                     {"turn_id":""}, {"transcript":" "}, {"session_id":"expired"}])
def test_no_provider_or_stale_session_authority(call, change):
    service, request, handler = call
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, {**request, **change})
    handler.assert_not_called()


def test_media_turns_reach_the_same_core_even_for_clock_and_smalltalk(call, monkeypatch):
    from eva.operations import voice_speaker_routing as routing
    from eva.operations.appliance_setup import ApplianceSetupService
    service, request, _ = call
    service._execute_codex_voice_delegation = lambda text: ApplianceSetupService._execute_codex_voice_delegation(service, text)
    service.private_pocket_handoff = None
    service._foreground_work = SimpleNamespace(begin=lambda: None, finish=lambda h: None)
    service._try_core_conversation_turn = Mock(return_value=("Resultaat", None))
    monkeypatch.setattr("eva.operations.appliance_setup.prepare_shared_voice_core_turn",
                        lambda svc, text, **kw: (text, "owner", None))
    monkeypatch.setattr(routing, "_unresolved_probe", lambda svc: False)
    for i, words in enumerate(("Hoe laat is het?", "Hoe gaat het?", "Tot later!")):
        result = submit_voice_turn(service, dict(request, turn_id=f"u{i}", transcript=words))
        assert result["text"] == "Resultaat"
        service._try_core_conversation_turn.assert_called_with(words, audience_mode="owner")
    assert service._try_core_conversation_turn.call_count == 3
    assert not getattr(service, "_voice_core_recent", None)
    lease = service._realtime_hub._codex_sessions["input"].bridge_lease
    assert not any(isinstance(key, tuple) for key in lease.current().extensions)


def test_direct_provider_uses_existing_key_but_cannot_auto_respond_or_use_tools(tmp_path, monkeypatch):
    hub = voice.RealtimeVoiceHub(tmp_path, delegated_turn_handler=Mock())
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    monkeypatch.setattr(hub, "_negotiate_direct_openai_webrtc", lambda **kw: ("v=0", "test"))
    try:
        config = hub.negotiate_openai_or_codex_webrtc(
            offer_sdp="v=0", model="gpt-realtime-2.1", voice="marin", stage_snapshot={},
            openai_api_key="not-a-key", codex_lease_path=tmp_path / "unused", media="input")
        assert config["media"] == "input" and config["turn_token"]
        assert config["voice"] == "marin"
        for name in ("session_update_ga", "session_update_beta"):
            session = config[name]["session"]
            audio = session["audio"]["input"] if name.endswith("_ga") else session
            assert not session["tools"]
            assert not audio["turn_detection"]["create_response"]
            assert not audio["turn_detection"]["interrupt_response"]
    finally:
        hub.close_all()


def test_paired_screen_requires_a_current_microphone_and_one_use_turn(tmp_path, monkeypatch):
    from tests.api.test_appliance_wizard import _paired_client, _service

    svc = _service(tmp_path)
    hub = svc._realtime_hub
    monkeypatch.setattr(svc, "_find_realtime_api_key", lambda name: "test")
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    monkeypatch.setattr(hub, "_negotiate_direct_openai_webrtc", lambda **kw: ("v=0", "test"))
    handler = Mock(return_value="De nulmeting.")
    monkeypatch.setattr(svc, "_execute_codex_voice_delegation", handler)
    client = _paired_client(svc)
    path = "/internal/v1/appliance/living/realtime/"
    offer = dict(offer_sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n",
                 for_live_call=True, client_id="screen")
    try:
        with monkeypatch.context() as legacy:
            legacy.setattr(hub, "negotiate_openai_or_codex_webrtc", lambda **kw: pytest.fail("uncontrolled session"))
            for live in (False, True):
                assert client.post(path+"webrtc", json={**offer, "for_live_call": live}).status_code == 409
        passive = client.post(path+"webrtc", json={**offer, "core_voice": 1, "for_live_call": False}).json()
        assert passive["media"] == "script" and "turn_token" not in passive
        assert not passive["session_update_ga"]["session"]["tools"]
        assert client.post(path+"stop", json={"session_id": passive["session_id"]}).status_code == 200
        data = client.post(path+"core/webrtc", json=offer).json()
        assert data["media"] == "input"
        body = dict(session_id=data["session_id"], turn_token=data["turn_token"])
        reader = client.post(path+"core/webrtc", json={**offer, **body, "for_live_call": False, "media":"render"}).json()
        assert reader["media"] == "render" and "turn_token" not in reader
        tail_offer = {**offer, **body, "for_live_call": False, "media":"render", "tail":True}
        tail = client.post(path+"core/webrtc", json=tail_offer).json()
        assert tail["media"] == "render" and "turn_token" not in tail
        assert set(hub._codex_sessions) == {x["session_id"] for x in (data, reader, tail)}
        replacement = client.post(path+"core/webrtc", json=tail_offer).json()
        assert set(hub._codex_sessions) == {x["session_id"] for x in (data, reader, replacement)}
        request = dict(body, turn_id="u1", transcript="Waarom?")
        assert client.post(path+"turn", json={**request, "session_id":replacement["session_id"]}).status_code == 409
        assert client.post(path+"turn", json=request, headers={"origin":"https://other.invalid"}).status_code == 403
        assert client.post(path+"turn", json=request).json() == {"turn_id":"u1", "text":"De nulmeting."}
        assert client.post(path+"turn", json=request).status_code == 409
        assert client.post(path+"stop", json=body).status_code == 200
        assert client.post(path+"turn", json=dict(request, turn_id="u2")).status_code == 409
        handler.assert_called_once_with("Waarom?")
        assert not hub._codex_sessions
    finally:
        hub.close_all()
        client.close()


def test_public_preview_is_inert_bounded_and_never_admits_a_turn(call):
    from eva.operations.voice_core_session import prepare_voice_turn

    service, request, handler = call
    with pytest.raises(InactiveTurn):
        prepare_voice_turn(service, dict(request, turn_token="wrong"))
    for words in ("Wat staat in mijn agenda?", "Zet het licht uit.", "Hoe laat is het in Tokyo?",
                  "Wat voor weer is het?", "Hoe laat is het? Nee, bel me.", "En morgen?"):
        assert prepare_voice_turn(service, dict(request, transcript=words))["text"] is None
    for _ in range(6):
        assert prepare_voice_turn(service, dict(request, transcript="Hoeveel is 18 plus 6?"))["text"] == "Dat is 24."
    with pytest.raises(InactiveTurn):
        prepare_voice_turn(service, request)
    handler.assert_not_called()
    submit_voice_turn(service, request)
    handler.assert_called_once_with(request["transcript"])
    with pytest.raises(InactiveTurn):
        prepare_voice_turn(service, request)
    assert prepare_voice_turn(service, dict(request, turn_id="next", transcript="Hoe laat is het?"))["text"]


def test_clock_words_recomputed_for_current_minute(monkeypatch):
    from datetime import datetime
    from eva.operations import public_computation as local

    clock = Mock()
    monkeypatch.setattr(local, "datetime", clock)
    clock.now.side_effect = [datetime(2026, 12, 18, 11, 33), datetime(2026, 12, 18, 11, 34),
                             datetime(2026, 12, 18, 12, 0), datetime(2026, 12, 18, 12, 2)]
    assert local.compute_public("Hoe laat is het?") == "Het is elf uur drieëndertig."
    assert local.compute_public("Hoe laat is het?") == "Het is elf uur vierendertig."
    assert local.compute_public("Hoe laat is het?") == "Het is twaalf uur."
    assert local.compute_public("Welke dag is het morgen?") == "Morgen is het zaterdag."


def test_audio_hint_never_submits_a_turn_or_returns_transcript(call, monkeypatch):
    from eva.operations import local_voice_preview
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = call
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
