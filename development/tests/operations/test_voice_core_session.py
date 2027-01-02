"""Synthetic session boundary, no live contact, recording or credentials."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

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
        with monkeypatch.context() as revoked:
            revoked.setattr(svc, "_find_realtime_api_key", lambda name: None)
            revoked.setattr(hub, "negotiate_openai_or_codex_webrtc", lambda **kw: pytest.fail("credential fallback"))
            assert client.post(path+"core/webrtc", json=tail_offer).status_code >= 400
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


@pytest.fixture
def local_reader(monkeypatch):
    """Run the real local reader lifecycle against a synthetic SDP pipe."""
    from threading import BoundedSemaphore, Event
    from eva.operations import display_stream as ds

    local, connected = BoundedSemaphore(1), BoundedSemaphore(1)
    monkeypatch.setattr(ds, "_LOCAL_CAPACITY", local)
    monkeypatch.setattr(ds, "_CAPACITY", connected)
    monkeypatch.setenv("EVA_DISPLAY_READER_PYTHON", "/local/reader")
    proc = MagicMock()
    proc.__enter__.return_value = proc
    proc.poll.return_value = None
    proc.stdin.write.side_effect = len
    spawn = Mock(return_value=proc)
    monkeypatch.setattr(ds.subprocess, "Popen", spawn)
    offered, ready = Event(), Event()

    def line(_, limit, seconds, check):
        check()
        if not offered.is_set():
            offered.set()
            return '"local SDP"'
        ready.set()
        return "ready"

    monkeypatch.setattr(ds, "_line", line)
    provider = Mock(return_value=(False, {"media": "render", "protocol": "codex_v3", "answer_sdp": "answer"}))
    monkeypatch.setattr(ds, "negotiate_voice", provider)

    def released():
        for slot in (local, connected):
            assert slot.acquire(timeout=2)
            slot.release()
        proc.kill.assert_called_once()

    return SimpleNamespace(spawn=spawn, proc=proc, provider=provider, offered=offered, ready=ready,
                           local=local, released=released)


@pytest.fixture
def wall_open(local_reader, monkeypatch, tmp_path):
    from eva.operations import display_speech, wall_task_audio
    from eva.operations.appliance_setup import ApplianceSetupService

    def start(service, event="wall"):
        service.runtime_root = tmp_path
        service.codex_auth_file = None
        service._load_state = lambda: {"profile": {"language": "nl-NL"}}
        service._record_active_voice_client = Mock()
        service._find_realtime_api_key = Mock(return_value=None)
        if event != "pocket":
            service.private_pocket_handoff = None
        monkeypatch.setattr(display_speech, "configured", lambda: True)
        monkeypatch.setattr(wall_task_audio, "warm", lambda _: event != "no_model")
        hub = service._realtime_hub

        def dial(**kw):
            assert kw["media"] == "input"
            assert kw["task_audio"] is (event not in ("empty", "no_pcm", "no_model"))
            if not kw["task_audio"]:
                local_reader.spawn.assert_not_called()
            else:
                # The offer is ready while the input SDP is still outstanding.
                assert local_reader.offered.wait(2)
                local_reader.proc.stdin.write.assert_not_called()
                local_reader.provider.assert_not_called()
            if event == "dial_error":
                raise RuntimeError("no answer")
            sid = "rt_cdx_opening"
            result = {"session_id": sid, "protocol": "codex_v3", "backend": "chatgpt_codex_webrtc",
                      "answer_sdp": "input SDP", **hub._register_media(sid, None, kw["client_id"], "input")}
            if event == "token":
                result["turn_token"] = "wrong"
            if event == "revoked":
                hub.stop_session(sid)
            return result

        monkeypatch.setattr(hub, "negotiate_openai_or_codex_webrtc", dial)
        offer = dict(offer_sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n",
                     for_live_call=True, direct_dialogue=True, core_voice=1, bind_speaker_turn=True,
                     display_audio=True, display_pcm=event != "no_pcm", task_audio=True, task_playback_proof=True,
                     client_id="" if event == "empty" else "display_screen")
        return ApplianceSetupService.start_realtime_webrtc_session(
            service, offer, private_pocket_cookie="pocket" if event == "pocket" else None)

    return start


@pytest.mark.parametrize("event", [
    "dial_error", "bind_error", "token", "revoked", "pocket", "empty", "no_pcm", "no_model",
])
def test_opening_releases_unbound_reader(call, wall_open, local_reader, monkeypatch, event):
    from eva.operations import voice_speaker_routing
    from eva.operations.appliance_setup import ApplianceSetupError
    from eva.operations.voice_core_session import microphone

    service, _, handler = call
    if event == "bind_error":
        monkeypatch.setattr(voice_speaker_routing, "bind_live_call_client", Mock(side_effect=RuntimeError("binding")))
    if event == "pocket":
        service.private_pocket_handoff = Mock()
        service.private_pocket_handoff.bind.return_value = True
    if event in ("dial_error", "bind_error", "token", "revoked"):
        with pytest.raises(ApplianceSetupError):
            wall_open(service, event)
    else:
        response = wall_open(service, event)
        _, turns = microphone(service._realtime_hub, response)
        assert bool(response.get("task_playback_proof")) == turns.task_playback_proof == (event != "no_pcm")
        assert turns.reader is None
        if event == "pocket":
            assert response["private_pocket"]
    if event in ("empty", "no_pcm", "no_model"):
        local_reader.spawn.assert_not_called()
    else:
        local_reader.spawn.assert_called_once()
        local_reader.released()
    local_reader.provider.assert_not_called()
    local_reader.proc.stdin.write.assert_not_called()
    handler.assert_not_called()


@pytest.mark.parametrize("early", [True, False])
def test_mic_hint_only_prepares_a_local_offer(call, monkeypatch, early):
    from eva.operations import display_stream
    from eva.operations.voice_core_session import bind_voice_input, microphone, prepare_voice_turn

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = True
    hint = dict(session_id=request["session_id"], turn_token=request["turn_token"],
                turn_id="local_1", stream_audio=True, warm_reader=True)
    thread = Mock()
    monkeypatch.setattr(display_stream.threading, "Thread", thread)
    if early:
        turns.task_enabled = True
        response = dict(session_id=request["session_id"], turn_token=request["turn_token"], task_audio=True)
        for extra in ({"turn_token": "unknown"}, {"private_pocket": True}, {"task_audio": False}):
            bind_voice_input(service, {**response, **extra}, "screen")
        thread.assert_not_called()
        bind_voice_input(service, response, "screen")
        assert thread.call_count == 1
        assert not turns.reader.connect.is_set() and not turns.reader.submitted.is_set()
    for extra in ({"turn_token": "unknown"}, {"transcript": "Schakel uit"}, {"pcm": "abc"}):
        with pytest.raises(InactiveTurn):
            prepare_voice_turn(service, {**hint, **extra})
    try:
        prepare_voice_turn(service, hint)
        prepare_voice_turn(service, hint)
        assert thread.call_count == 1
        assert not turns.reader.connect.is_set() and not turns.reader.submitted.is_set()
        reader = turns.reader
        reader.claimed = True
        prepare_voice_turn(service, dict(hint, turn_id="local_2"))
        assert turns.reader is reader and not reader.stop.is_set()
        reader.claimed = False
        assert not turns.expected and not turns.seen
        handler.assert_not_called()
        prepare_voice_turn(service, dict(request, stream_audio=True, handoff=True))
        assert turns.reader.connect.is_set() and not turns.reader.submitted.is_set()
    finally:
        if turns.reader:
            display_stream._LOCAL_CAPACITY.release()


def test_wall_previews_only_open_a_reader_for_a_handoff_or_public_computation(call, monkeypatch):
    from eva.operations import display_stream
    from eva.operations.voice_core_session import microphone, prepare_voice_turn

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = True
    prepare = Mock()
    monkeypatch.setattr(display_stream, "prepare", prepare)
    fragment = dict(request, stream_audio=True, transcript="Vertel eens iets leuks")
    for flag in (None, False, "true", 1):
        assert prepare_voice_turn(service, dict(fragment, handoff=flag))["text"] is None
    prepare.assert_not_called()
    prepare_voice_turn(service, dict(fragment, handoff=True))
    assert prepare.call_count == 1 and prepare.call_args.kwargs["preview"] is None
    assert prepare_voice_turn(service, dict(fragment, transcript="Hoeveel is 18 plus 6?"))["text"] is None
    assert prepare.call_count == 2 and prepare.call_args.kwargs["preview"] == "Dat is 24."
    hint = prepare_voice_turn(service, dict(fragment, transcript="Blijft het morgen droog?"))
    assert hint["text"] is None and hint["preview_complete"] is True
    assert prepare.call_count == 3 and prepare.call_args.kwargs["preview"] is None
    assert not turns.seen
    handler.assert_not_called()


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


def test_reader_pins_microphone_transport_after_setting_change(tmp_path, monkeypatch):
    from eva.operations.voice_core_session import negotiate_voice

    hub = voice.RealtimeVoiceHub(tmp_path, delegated_turn_handler=Mock())
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    state = {"profile": {"language": "nl-NL"},
             "realtime_voice": {"model": "gpt-realtime-2.1-mini", "voice": "maple"}}
    service = SimpleNamespace(_realtime_hub=hub, _record_active_voice_client=Mock(),
                              runtime_root=tmp_path, codex_auth_file=None,
                              _load_state=Mock(return_value=state),
                              _find_realtime_api_key=Mock(return_value=None))
    calls = []

    def negotiate(**kw):
        calls.append(kw)
        sid = "rt_cdx_parent" if kw["media"] == "input" else f"rt_read_{len(calls)}"
        return {"session_id": sid, "protocol": "codex_v3",
                "model": kw["model"] if len(calls) < 4 else "gpt-live-1-codex", "voice": kw["voice"],
                **hub._register_media(sid, None, kw["client_id"], kw["media"])}

    monkeypatch.setattr(hub, "negotiate_openai_or_codex_webrtc", negotiate)
    try:
        _, data = negotiate_voice(service, dict(
            offer_sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n",
            for_live_call=True, direct_dialogue=True, client_id="screen", core_voice=1))
        reader = dict(session_id=data["session_id"], turn_token=data["turn_token"],
                      media="render", for_live_call=False, offer_sdp="v=0",
                      model="gpt-realtime-2.1", voice="sol")
        state["profile"]["language"] = "de-DE"
        state["realtime_voice"]["voice"] = "cove"
        service._find_realtime_api_key.return_value = "newly-configured"
        with pytest.raises(InactiveTurn):
            negotiate_voice(service, dict(reader, turn_token="stale"))
        for tail in (False, True):
            live, result = negotiate_voice(service, dict(reader, tail=tail))
            assert not live and "turn_token" not in result
            assert calls[-1]["model"] == "gpt-realtime-2.1-mini"
            assert calls[-1]["voice"] == "maple" and calls[-1]["openai_api_key"] is None
            assert calls[-1]["stage_snapshot"] == {"household": {"guest_mode_active": True, "language": "nl-NL"}}
        service._load_state.assert_called_once()
        service._find_realtime_api_key.assert_called_once()
        with pytest.raises(InactiveTurn):
            negotiate_voice(service, reader)
        assert "rt_read_4" not in hub._codex_sessions and data["session_id"] in hub._codex_sessions
        hub.stop_session(data["session_id"])
        with pytest.raises(InactiveTurn):
            negotiate_voice(service, reader)
        assert len(calls) == 4
    finally:
        hub.close_all()


async def _play_reply(service, body, text, event):
    from collections.abc import AsyncGenerator
    from starlette.responses import StreamingResponse
    from eva.operations.display_speech import speak

    response = speak(service, dict(body, speech_for=body["turn_id"], text=text))
    assert isinstance(response, StreamingResponse)
    assert isinstance(response.body_iterator, AsyncGenerator)
    async for _ in response.body_iterator:
        if event == "interrupted":
            await response.body_iterator.aclose()
            break


@pytest.mark.parametrize("event", [
    "chain", "guest", "switch", "missing", "wrong_id", "expired", "depth", "interrupted", "no_proof", "other",
])
def test_spoken_room_requires_fresh_core_and_previous_owner_playback(call, monkeypatch, event):
    import asyncio
    from time import monotonic
    from eva.application.direct_contact import after_unbound_turn, routing_text
    from eva.operations import display_stream, voice_speaker_routing as routing, wall_dashboard
    from eva.operations.appliance_core_reply import spoken_result
    from eva.operations.voice_core_session import microphone

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = True
    service._load_state = lambda: {}
    service.private_pocket_handoff = None
    service._foreground_work = Mock()
    service._fastpath = SimpleNamespace(verified_home_read=Mock(return_value="Verouderd."))
    handler.side_effect = lambda text: routing.live_codex_reply(
        service, voice.current_codex_voice_call(), text, routing.prepare_shared_voice_core_turn, timeout=2,
    )
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    identity = {"display_name": "Test", "similarity_pct": 90}
    probe = Mock(return_value=(identity, "owner-test", "owner", None))
    monkeypatch.setattr(routing, "_speaker_route", probe)
    questions = [
        "Hoe warm is het in de woonkamer?", "Wat is daar nu de temperatuur?",
        "En de luchtvochtigheid?", "En in de keuken?", "Nee, ik bedoel de woonkamer.",
    ]
    answers = ["20 graden.", "21 graden.", "52 procent.", "46 procent.", "53 procent."]
    explicit = [
        questions[0], "Wat is de temperatuur in de woonkamer?", "Wat is de luchtvochtigheid in de woonkamer?",
        "Wat is de luchtvochtigheid in de keuken?", "Wat is de luchtvochtigheid in de woonkamer?",
    ]
    provider = "model" if event == "no_proof" else "core:room-measurement"
    service._try_core_conversation_turn = Mock(side_effect=[
        (spoken_result(text, provider), None) for text in answers
    ] if event == "chain" else [(spoken_result(answers[0], provider), None), ("Welke kamer?", None)])

    for i, words in enumerate(questions if event == "chain" else questions[:2]):
        if i and event == "guest":
            probe.return_value = (None, "", "guest", None)
        if i and event == "switch":
            probe.return_value = (identity, "owner-other", "owner", None)
        if i and event == "expired":
            assert turns.room_ref is not None
            turns.room_ref = turns.room_ref._replace(until=monotonic() - 1)
        if i and event == "depth":
            assert turns.room_ref is not None
            turns.room_ref = turns.room_ref._replace(depth=7)
        if i and event == "other":
            turns.admit("intervening")
        body = dict(request, turn_id=f"u{i}", transcript=words, stream_audio=True)
        if i and event != "missing":
            body["played_turn_id"] = "alien" if event == "wrong_id" else f"u{i-1}"
        output = turns.reader = display_stream._Output(capacity=3)
        output.packets.put_nowait("AQI=")
        output.packets.put_nowait(None)
        result = submit_voice_turn(service, body)
        with pytest.raises(InactiveTurn):
            submit_voice_turn(service, body)
        assert service._try_core_conversation_turn.call_count == i + 1
        sent = service._try_core_conversation_turn.call_args
        if i and event != "chain":
            assert turns.room_ref is None and not result.get("room_reading")
            assert "woonkamer" not in sent.args[0]
            assert result["text"] == "Welke kamer?"
            if event == "guest":
                assert sent.kwargs["audience_mode"] == "guest"
            else:
                assert after_unbound_turn(sent.args[0])
            break
        assert routing_text(sent.args[0]) == explicit[i]
        assert sent.args[0].startswith("[Stemherkenning:")
        assert result["text"] == answers[i]
        assert bool(result.get("room_reading")) == (event != "no_proof")
        asyncio.run(_play_reply(service, body, result["text"], event))
        if event in {"interrupted", "no_proof"}:
            assert turns.room_ref is None
        else:
            assert turns.room_ref is not None and turns.room_ref.delivered
            assert answers[i] not in repr(turns.room_ref)
            if not i:
                until = turns.room_ref.until
            assert turns.room_ref.until == until and turns.room_ref.depth == i + 1
    service._fastpath.verified_home_read.assert_not_called()


def test_quiet_input_preserves_one_weather_subject_without_extending_it(call):
    from eva.operations.appliance_core_reply import PublicFact
    from eva.operations.voice_core_session import microphone
    from eva.operations.voice_speaker_routing import InconclusiveVoice

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = True
    handler.side_effect = [PublicFact("Het is droog."), InconclusiveVoice("Nog eens?"),
                           PublicFact("Het blijft droog."), "Ik weet het niet."]
    submit_voice_turn(service, request)
    prior = turns.last_public
    assert prior and prior[0].kind == "weather"
    submit_voice_turn(service, dict(request, turn_id="quiet", transcript="eh"))
    assert turns.last_public is prior
    submit_voice_turn(service, dict(request, turn_id="visitor", transcript="En morgen?"))
    assert handler.call_args.args == ("En morgen? [Opnieuw lezen uit Home Assistant: het weer morgen]",)
    turns.last_public = prior[0], 0
    submit_voice_turn(service, dict(request, turn_id="expired", transcript="En morgen?"))
    assert handler.call_args.args == ("En morgen?",)
    assert turns.last_public is None


def test_native_preview_budget_recovers_without_reopening_a_completed_input(call, monkeypatch):
    from eva.operations import voice_core_session as sessions

    service, request, handler = call
    _, turns = sessions.microphone(service._realtime_hub, request)
    turns.server_audio = True
    clock = SimpleNamespace(monotonic=lambda: 10.)
    monkeypatch.setattr(sessions, "time", clock)
    for i in range(60):
        turns.preview(f"fragment_{i}")
    with pytest.raises(InactiveTurn):
        turns.preview("another")
    turns.admit("fragment_0")
    clock.monotonic = lambda: 40.
    turns.preview("another")
    with pytest.raises(InactiveTurn):
        turns.preview("fragment_0")
    handler.assert_not_called()


def test_one_native_task_grammar_for_all_transcript_sources():
    from eva.adapters.local_tokenizer import native_text

    route = native_text()
    for words in ("Is de kaart al klaar?", "IS HET GELUKT MET MIJN KAART!", "Is  de   kaart af"):
        assert route.named_task_topic(words).lower() == "kaart"
        assert not route.previous_task_status(words)
    assert route.previous_task_status("Hoe ver ben je?")
    for words in ("Is het gelukt?", "Is de kaart af? Doe het nog eens.", "Is de kaart\nklaar?", "Nee, stop"):
        assert route.named_task_topic(words) is None


def test_local_task_checks_exact_quiet_suffix_across_pcm_chunks():
    import base64
    import struct
    from eva.adapters.local_tokenizer import native_text

    read = native_text().pcm_task_chunk
    for level, count in ((-32768, 0), (34, 0), (33, 320), (-33, 320)):
        data = bytes(640) + struct.pack("<h", level) * 320 + bytes(640 * 5)
        assert read(base64.b64encode(data).decode(), 320) == (data, 5*320 + (count + 320 if count else 0))
    for raw, offset in ((bytes(639), 0), (bytes(640), 1), (bytes(640), 64000)):
        with pytest.raises(ValueError):
            read(base64.b64encode(raw).decode(), offset)


@pytest.mark.parametrize("event", [
    "active", "opening", "loading", "capacity", "unavailable", "silent", "bad_pcm", "bad_offset",
    "cached", "paid", "busy", "lost",
])
def test_first_accepted_voiced_packet_opens_only_a_muted_reader(call, monkeypatch, tmp_path, event):
    import base64

    from eva.operations import display_stream, wall_task_audio
    from eva.operations.voice_core_session import _ReaderVoice, microphone, prepare_voice_audio

    service, request, handler = call
    live, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = turns.task_enabled = True
    protocol = "openai_realtime" if event == "paid" else "codex_v3"
    turns.reader_voice = _ReaderVoice(protocol, "test", "test", "voice", "nl")
    clock = SimpleNamespace(monotonic=lambda: 10.0)
    monkeypatch.setattr(display_stream, "time", clock)
    output = turns.reader = display_stream._Output(local_only=True)
    if event == "cached":
        turns.last_clip = (b"key", 30.0, ("pcm",), ("owner", "test"))
    if event == "busy":
        output.claimed = True
    decoder = Mock()

    def decode(_):
        assert output.connect.is_set() == (event in ("active", "opening"))
        assert not output.submitted.is_set() and not output.text and turns.expected is None
        return False

    decoder.AcceptWaveform.side_effect = decode
    monkeypatch.setattr(wall_task_audio, "_model", (tmp_path, object()))
    monkeypatch.setattr(wall_task_audio, "_model_path", lambda _: tmp_path)
    monkeypatch.setattr(wall_task_audio, "_last_use", wall_task_audio.time.monotonic())
    monkeypatch.setattr(wall_task_audio, "_speaker_requested_at", wall_task_audio._last_use)
    monkeypatch.setattr(wall_task_audio, "import_module", lambda _: SimpleNamespace(KaldiRecognizer=lambda *_: decoder))
    monkeypatch.setattr(wall_task_audio, "threading", SimpleNamespace(Timer=Mock()))
    monkeypatch.setattr(wall_task_audio, "_clips", {1: object(), 2: object()} if event == "capacity" else {})
    if event in ("loading", "unavailable"):
        monkeypatch.setattr(wall_task_audio, "_model", None)
        monkeypatch.setattr(wall_task_audio, "_loading", tmp_path if event == "loading" else None)
        monkeypatch.setattr(wall_task_audio, "_failed", tmp_path if event == "unavailable" else None)
    wait = Mock(return_value=False)
    monkeypatch.setattr(wall_task_audio._LOCK, "wait_for", wait)
    prepare = Mock(wraps=display_stream.prepare_task_reader)
    monkeypatch.setattr(display_stream, "prepare_task_reader", prepare)
    data = b"\0\0" if event == "silent" else b"\x00\x08"
    packet = dict(request, task_audio=True, turn_id="local_1", final=event == "opening",
                  pcm=base64.b64encode(data * 5120).decode(), offset=0)
    if event == "bad_pcm":
        packet["pcm"] = "!"
    if event == "bad_offset":
        packet["offset"] = 320
    if event == "lost":
        service._realtime_hub.stop_session(request["session_id"])
        with pytest.raises(InactiveTurn):
            prepare_voice_audio(service, packet)
    else:
        assert not prepare_voice_audio(service, packet)["matched"]
    assert wait.call_count == int(event == "loading")
    if event == "loading":
        assert wait.call_args.kwargs["timeout"] == 0.18
    no_decoder = event in ("loading", "capacity", "unavailable")
    assert output.connect.is_set() == (no_decoder or event in ("active", "opening"))
    assert turns.reader is output and not output.submitted.is_set() and turns.current is None
    if no_decoder:
        assert not prepare_voice_audio(service, dict(packet, offset=5120, final=True))["matched"]
        decoder.AcceptWaveform.assert_not_called()
        assert turns.task_match is None
    if event == "active":
        clock.monotonic = lambda: 12.0
        assert not prepare_voice_audio(service, dict(packet, offset=5120))["matched"]
        assert output.offer_until == 16.0 and not output.expired()
        clock.monotonic = lambda: 16.0
        assert output.expired()
        with pytest.raises(InactiveTurn):
            output.check(service, live, turns)
        assert output.stop.is_set()
    if no_decoder or event in ("active", "opening"):
        prepare.assert_called_once_with(service, live, turns, "local_1", None)
    decoder.FinalResult.assert_not_called()
    handler.assert_not_called()


@pytest.mark.parametrize("event", ["ready", "revoked", "replaced", "final", "silent"])
def test_cold_decoder_preserves_the_opening_until_the_last_quiet_frame(call, monkeypatch, tmp_path, event):
    import base64

    from eva.operations import display_stream, wall_task_audio as wall
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = turns.task_enabled = True
    decoder = Mock()
    decoder.AcceptWaveform.return_value = False
    decoder.FinalResult.return_value = '{"text":"is de kaart klaar"}'
    monkeypatch.setattr(wall, "_model_path", lambda _: tmp_path)
    monkeypatch.setattr(wall, "_model", None)
    monkeypatch.setattr(wall, "_first_decoder", None)
    monkeypatch.setattr(wall, "_loading", tmp_path)
    monkeypatch.setattr(wall, "_last_use", 0.0)
    monkeypatch.setattr(wall, "_clips", {})
    monkeypatch.setattr(wall, "threading", SimpleNamespace(Timer=Mock()))
    reader = Mock()
    monkeypatch.setattr(display_stream, "prepare_task_reader", reader)
    monkeypatch.setattr(display_stream, "prepare", Mock())

    def publish(predicate, timeout):
        # Connect while the turn is still live. The reader is muted and no
        # audio may be decoded if the turn changes during the wait.
        reader.assert_called_once()
        wall._model, wall._first_decoder, wall._loading = (tmp_path, object()), decoder, None
        if event == "revoked":
            service._voice_call_client_bindings.clear()
        if event == "replaced":
            turns.current = "replacement"
        return predicate()

    wait = Mock(side_effect=publish)
    monkeypatch.setattr(wall._LOCK, "wait_for", wait)
    voiced = bytes(10240) if event == "silent" else bytes((0, 8)) * 5120
    prefix = voiced + bytes(8 * 640)
    opening = dict(request, task_audio=True, turn_id="local_1", final=event == "final",
                   pcm=base64.b64encode(prefix).decode(), offset=0)
    if event == "revoked":
        with pytest.raises(RuntimeError):
            prepare_voice_audio(service, opening)
    else:
        assert not prepare_voice_audio(service, opening)["matched"]
    if event in ("final", "silent"):
        wait.assert_not_called()
    else:
        assert wait.call_count == 1 and wait.call_args.kwargs["timeout"] == .02
    if event == "ready":
        decoder.AcceptWaveform.assert_called_once_with(prefix)
        decoder.FinalResult.assert_not_called()
        tail = bytes(640)
        last = dict(opening, final=True, offset=len(prefix) // 2, pcm=base64.b64encode(tail).decode())
        assert prepare_voice_audio(service, last)["matched"]
        assert decoder.AcceptWaveform.call_count == 2
        decoder.AcceptWaveform.assert_called_with(tail)
        decoder.FinalResult.assert_called_once_with()
    else:
        decoder.AcceptWaveform.assert_not_called()
        assert turns.task_match is None
    assert reader.call_count == int(event != "silent")
    assert not wall._clips
    handler.assert_not_called()


@pytest.mark.parametrize("final, words", [
    (False, "Is de kaart klaar?"), (True, "Hoe ver ben je?"), (True, "Is de kaart klaar? Stop ook de lamp."),
])
def test_partial_or_unnamed_local_audio_cannot_claim_a_task(call, monkeypatch, final, words):
    from eva.operations import wall_task_audio
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = turns.task_enabled = True
    monkeypatch.setattr(wall_task_audio, "process", lambda *_: words)
    packet = dict(request, turn_id="local_1", task_audio=True, stream_audio=True)
    packet.pop("transcript")
    result = prepare_voice_audio(service, dict(packet, pcm="AA==", offset=0, final=final))
    assert not result["matched"] and result["utterance"] is None and turns.task_match is None
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, packet)
    handler.assert_not_called()


@pytest.mark.parametrize("event", ["guest", "room", "home", "member", "changed", "miss", "no_sample", "stale"])
def test_local_room_requires_a_current_sample_and_fresh_source(call, monkeypatch, event):
    from time import monotonic
    from eva.operations import appliance_maintenance_status, display_stream, voice_speaker_routing as routing
    from eva.operations import wall_dashboard, wall_task_audio
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = call
    service.core_base_url = "http://127.0.0.1"
    service._secrets_dir = lambda: Path(".")
    service._load_state = lambda: {}
    service._record_active_voice_client = Mock()
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = turns.task_enabled = True
    words = "hoe warm is het in huis" if event != "room" else "hoe warm is het in de woonkamer"
    monkeypatch.setattr(wall_task_audio, "process", lambda *_: words)
    monkeypatch.setattr(display_stream, "prepare", lambda *a, **k: None)
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    audio = dict(request, turn_id="local_1", task_audio=True, stream_audio=True)
    audio.pop("transcript")
    packet = dict(audio, pcm="AA==", offset=0, final=True)
    assert not prepare_voice_audio(service, packet)["matched"]  # older display
    assert prepare_voice_audio(service, dict(packet, local_rooms=True))["read_kind"] == "room"
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, dict(audio, transcript=words))

    guest = event in ("guest", "no_sample", "changed", "miss", "stale")
    def publish(turn):
        assert routing.record_live_speaker_match(
            service, {"status": "unknown_voice"}, started_at=monotonic(),
            client_id="screen", speaker_turn=f"input:{turn}",
        )
    if guest:
        monkeypatch.setattr(routing, "_is_biometric_shield_active", lambda _: True)
        if event != "no_sample":
            publish("local_1")
        if event == "stale":
            service._latest_live_speaker_match = (monotonic() - 40, service._latest_live_speaker_match[1])
    else:
        mode = "household_member" if event == "member" else "owner"
        monkeypatch.setattr(routing, "_speaker_route", Mock(return_value=(
            {"display_name": "Test"}, "member-test" if event == "member" else "owner-test", mode, "test",
        )))
    def read(*args, payload, **kw):
        assert args[2:] == ("POST", "/internal/v1/dashboard/work/spoken-room")
        assert payload == {"text": words, "audience_mode": "guest" if guest else "owner"}
        if event == "changed":
            publish("local_2")
        return {"text": None if event == "miss" else "Het is twintig graden."}
    lookup = Mock(side_effect=read)
    monkeypatch.setattr(appliance_maintenance_status, "local_work_read", lookup)
    if event == "changed":
        with pytest.raises(InactiveTurn):
            submit_voice_turn(service, audio)
        assert not turns.expected
    else:
        result = submit_voice_turn(service, audio)
        if event in ("member", "miss", "no_sample", "stale"):
            assert result.get("task_miss") and not turns.expected and not turns.current
        else:
            assert result["local_room"] and result["text"] == "Het is twintig graden."
            assert bool(result.get("guest_reply")) == guest
            assert bool(result.get("room_reading")) == (event == "room")
            assert bool(turns.reader_identity) == (not guest)
            assert turns.expected and not turns.private_task and not turns.public_fact
            assert bool(turns.room_ref) == (event == "room")
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, audio)
    assert lookup.call_count == (0 if event in ("member", "no_sample", "stale") else 1)
    handler.assert_not_called()


def test_first_spoken_task_read_only_miss_and_fresh_result(call, monkeypatch):
    from eva.operations import appliance_maintenance_status, display_stream, voice_speaker_routing, wall_dashboard, wall_task_audio
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = call
    service._load_state = lambda: {}
    service.core_base_url = "http://127.0.0.1"
    service._secrets_dir = lambda: Path(".")
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = turns.task_enabled = True
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    monkeypatch.setattr(display_stream, "prepare", lambda *a, **kw: None)
    monkeypatch.setattr(wall_task_audio, "process", lambda *_: "is de kaart klaar")
    checks = []
    def verify(*a, claim=False, **kw):
        checks.append(claim)
        return {"display_name": "Test"}, "owner-test", "owner", "test"
    monkeypatch.setattr(voice_speaker_routing, "_speaker_route", verify)
    unavailable = "Ik kan nu niet controleren of het gelukt is. Ik voer niets opnieuw uit."
    answers = iter([{"text": None}, None, {"text": "De kaart staat klaar."},
                    {"text": "oud", "error": True}, {"text": "De kaart is aangepast."}])
    monkeypatch.setattr(appliance_maintenance_status, "local_work_read", lambda *a, **kw: next(answers))
    for index, expected in enumerate([None, unavailable, "De kaart staat klaar.", unavailable, "De kaart is aangepast."]):
        data = dict(request, turn_id=f"local_{index}", task_audio=True, stream_audio=True)
        data.pop("transcript")
        assert prepare_voice_audio(service, dict(data, pcm="AA==", offset=0, final=True))["matched"]
        result = submit_voice_turn(service, data)
        if index == 0:
            assert result["task_miss"] and turns.current is None
        else:
            assert result["text"] == expected
        with pytest.raises(InactiveTurn):
            submit_voice_turn(service, data)
    assert checks == [False] + [False, True] * 4
    handler.assert_not_called()
    # A local answer is not in the conversation journal. Do not silently
    # attach the next question to an older named task in that journal.
    from time import monotonic
    from eva.application.direct_contact import after_unbound_turn
    from eva.operations.spoken_continuation import deliver_once

    current, _ = microphone(service._realtime_hub, request)
    submit = Mock(return_value=("Welke opdracht?", None))
    words = "Hoe ver ben je?"
    deliver_once(service, current, words, "owner", None, words, monotonic() + 1, None, submit)
    assert after_unbound_turn(submit.call_args.args[1])


@pytest.mark.parametrize("event", [
    "changed", "different_owner", "guest", "lost_label", "expired", "interrupted", "gone", "home",
    "played", "wrong_playback", "missing_playback", "home_core", "switch_during_read", "switch_without_ref",
])
def test_local_task_followup_needs_completed_audio_and_same_fresh_speaker(call, monkeypatch, event):
    import asyncio
    from time import monotonic
    from eva.application.direct_contact import after_unbound_turn
    from eva.application.work_result_presentation import UNCONFIRMED_WORK
    from eva.operations import appliance_maintenance_status, display_stream, voice_speaker_routing as routing
    from eva.operations import wall_dashboard, wall_task_audio
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = turns.task_enabled = True
    service._load_state = lambda: {}
    service.core_base_url = "http://127.0.0.1"
    service._secrets_dir = lambda: Path(".")
    service.private_pocket_handoff = None
    service._foreground_work = Mock()
    service._try_core_conversation_turn = Mock(return_value=("Welke opdracht?", None))
    service._fastpath = SimpleNamespace(verified_home_read=Mock(return_value="Twintig graden."))
    handler.side_effect = lambda text: routing.live_codex_reply(
        service, voice.current_codex_voice_call(), text, routing.prepare_shared_voice_core_turn, timeout=2,
    )
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    monkeypatch.setattr(display_stream, "prepare", lambda *a, **k: None)
    monkeypatch.setattr(wall_task_audio, "process", lambda *_: "is de kaart klaar")
    monkeypatch.setattr(wall_task_audio, "warm", lambda _: True)
    identity = {"display_name": "Test", "similarity_pct": 90}
    probe = Mock(return_value=(identity, "owner-test", "owner", None))
    monkeypatch.setattr(routing, "_speaker_route", probe)
    token = "A" * 32
    lookup = Mock(side_effect=[
        {"text": "Nog bezig.", "task_ref": token},
        {"text": None if event == "gone" else "De kaart is geplaatst."},
    ])
    monkeypatch.setattr(appliance_maintenance_status, "local_work_read", lookup)
    audio = dict(request, turn_id="local_1", task_audio=True, stream_audio=True)
    audio.pop("transcript")
    assert prepare_voice_audio(service, dict(audio, pcm="AA==", offset=0, final=True))["matched"]
    if event in {"switch_during_read", "switch_without_ref"}:
        # Identical role, name and score do not establish the same speaker.
        probe.side_effect = [probe.return_value, (identity, "owner-other", "owner", None)]
        if event == "switch_without_ref":
            lookup.side_effect = [{"text": "Nog bezig."}]
        with pytest.raises(InactiveTurn):
            submit_voice_turn(service, audio)
        lookup.assert_called_once()
        assert probe.call_args.kwargs == {"claim": True, "recheck": True}
        assert turns.task_ref is turns.reader_identity is turns.expected is None
        handler.assert_not_called()
        return
    first = submit_voice_turn(service, audio)
    assert first == {"turn_id": "local_1", "task_audio": True, "text": "Nog bezig."}
    assert turns.task_ref and not turns.task_ref.delivered
    assert turns.reader_identity == ("owner", "", "owner-test")
    turns.last_clip = (display_stream._digest(first["text"]), monotonic() + 10, ("AQI=",), turns.reader_identity)

    asyncio.run(_play_reply(service, audio, first["text"], event))
    if event == "interrupted":
        assert turns.task_ref is None
    else:
        assert turns.task_ref and turns.task_ref.delivered
    if event == "different_owner":
        probe.return_value = (identity, "owner-other", "owner", None)
    elif event == "guest":
        probe.return_value = (None, "", "guest", None)
    elif event == "lost_label":
        identity["display_name"] = ""
    elif event == "expired":
        turns.task_ref = turns.task_ref._replace(until=monotonic() - 1)
    elif event == "home":
        submit_voice_turn(service, dict(request, turn_id="home", transcript="Welke lampen staan er aan?"))
        service._fastpath.verified_home_read.assert_called_once()
    elif event == "home_core":
        submit_voice_turn(service, dict(request, turn_id="home", transcript="Hoe warm is het binnen?"))
        service._fastpath.verified_home_read.assert_not_called()
        service._try_core_conversation_turn.assert_called_once()
        assert after_unbound_turn(service._try_core_conversation_turn.call_args.args[0])
        service._try_core_conversation_turn.reset_mock()

    final = dict(request, transcript="Hoe ver ben je?", stream_audio=True)
    if event in {"played", "wrong_playback", "missing_playback"}:
        turns.task_playback_proof = True
        if event != "missing_playback":
            final["played_turn_id"] = "local_1" if event == "played" else "other"
    result = submit_voice_turn(service, final)
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, final)
    assert turns.task_ref is None and token not in repr(result)
    if event in {"changed", "gone", "played"}:
        assert lookup.call_count == 2
        payload = lookup.call_args.kwargs["payload"]
        assert payload["task_ref"] == token and payload["text"].endswith(final["transcript"])
        assert result["text"] == (UNCONFIRMED_WORK if event == "gone" else "De kaart is geplaatst.")
        service._try_core_conversation_turn.assert_not_called()
    else:
        lookup.assert_called_once()
        service._try_core_conversation_turn.assert_called_once()
        sent = service._try_core_conversation_turn.call_args
        if event == "guest":
            assert sent.kwargs["audience_mode"] == "guest"
        elif event != "home_core":
            assert after_unbound_turn(sent.args[0])
        assert result["text"] == "Welke opdracht?"


@pytest.mark.parametrize("event", ["played", "interrupted", "missing", "other", "switch", "newline", "history"])
def test_core_task_playback_cannot_borrow_a_previous_speaker_or_turn(call, monkeypatch, event):
    import asyncio
    from eva.application.direct_contact import after_unbound_turn
    from eva.operations import display_stream, voice_speaker_routing as routing, wall_dashboard, wall_task_audio
    from eva.operations.appliance_core_reply import PrivateTask
    from eva.operations.voice_core_session import microphone

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = turns.task_playback_proof = True
    service._load_state = lambda: {}
    service.private_pocket_handoff = None
    service._foreground_work = Mock()
    service._try_core_conversation_turn = Mock(side_effect=[
        (PrivateTask("Nog bezig."), None), ("Volgende beurt.", None),
    ])
    handler.side_effect = lambda text: routing.live_codex_reply(
        service, voice.current_codex_voice_call(), text, routing.prepare_shared_voice_core_turn, timeout=2,
    )
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    monkeypatch.setattr(display_stream, "prepare", lambda *a, **k: None)
    monkeypatch.setattr(wall_task_audio, "warm", lambda _: True)
    identity = {"display_name": "Test", "similarity_pct": 90}
    probe = Mock(return_value=(identity, "owner-test", "owner", None))
    monkeypatch.setattr(routing, "_speaker_route", probe)
    first = dict(request, turn_id="first", transcript="Is de plattegrond gelukt?", stream_audio=True)
    result = submit_voice_turn(service, first)
    assert result["task_audio"] and turns.task_ref and turns.task_ref.token is None
    output = turns.reader = display_stream._Output(capacity=3)
    output.packets.put_nowait("AQI=")
    output.packets.put_nowait(None)
    asyncio.run(_play_reply(service, first, result["text"], event))
    suffix = {"newline": "\n", "history": "\n[Eerder in dit lopende spraakgesprek: x]"}.get(event, "")
    final = dict(request, turn_id="next", transcript="Hoe ver ben je?" + suffix, stream_audio=True)
    if event not in {"missing", "newline", "history"}:
        final["played_turn_id"] = "alien" if event == "other" else "first"
    if event == "switch":
        probe.return_value = (identity, "owner-other", "owner", None)
    submit_voice_turn(service, final)
    assert service._try_core_conversation_turn.call_count == 2
    assert after_unbound_turn(service._try_core_conversation_turn.call_args.args[0]) == (event != "played")


@pytest.mark.parametrize("role", ["owner", "guest"])
def test_repeat_needs_local_match_and_a_fresh_owner_check(call, monkeypatch, role):
    import asyncio
    from eva.operations import display_stream, voice_core_session, voice_speaker_routing, wall_dashboard, wall_task_audio
    from eva.operations.appliance_core_reply import spoken_result
    from eva.operations.display_speech import speak
    from eva.operations.voice_core_session import microphone, prepare_voice_audio

    service, request, handler = call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = True
    clock = SimpleNamespace(monotonic=lambda: 100.0)
    monkeypatch.setattr(display_stream, "time", clock)
    monkeypatch.setattr(voice_core_session, "time", clock)
    service._load_state = lambda: {}
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    monkeypatch.setattr(wall_task_audio, "warm", lambda _: True)
    from eva.operations import appliance_maintenance_status
    service.core_base_url = "http://127.0.0.1"
    service._secrets_dir = lambda: Path(".")
    monkeypatch.setattr(appliance_maintenance_status, "local_work_read", lambda *a, **kw: {"text": "Een resultaat. " * 20})
    output = turns.reader = display_stream._Output(capacity=240)
    output.reusable = True
    for _ in range(227):
        output.packets.put_nowait("AQI=")
    output.packets.put_nowait(None)
    def reply(_):
        turns.reader_identity = ("owner", "test", "owner-test")
        return spoken_result("Een resultaat. " * 20, "core:private-task")
    handler.side_effect = reply
    body = dict(request, stream_audio=True, transcript="Is de kaart klaar?")
    approved = submit_voice_turn(service, body)
    assert approved["task_audio"]
    async def consume(stream):
        return [r async for r in stream.body_iterator]
    read = dict(body, speech_for=body["turn_id"], text=approved["text"])
    assert len(asyncio.run(consume(speak(service, read)))) == 228
    assert turns.last_clip and not turns.public_fact
    assert turns.last_clip[1] == 130.0
    warmups = []
    monkeypatch.setattr(display_stream, "prepare", lambda *args, **kw: warmups.append(args[3]))
    hint = dict(session_id=request["session_id"], turn_token=request["turn_token"],
                turn_id="local_1", task_audio=True, stream_audio=True)
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, hint)
    monkeypatch.setattr(wall_task_audio, "process", lambda *_: "is de kaart klaar")
    clock.monotonic = lambda: 105.0
    assert prepare_voice_audio(service, dict(hint, pcm="AA==", offset=0, final=True))["matched"]
    monkeypatch.setattr(voice_speaker_routing, "_speaker_route",
                        lambda *a, **kw: ({"display_name": "Test"}, "owner-test", role, "test"))
    if role == "guest":
        with pytest.raises(InactiveTurn):
            submit_voice_turn(service, hint)
    else:
        from starlette.responses import StreamingResponse
        for tid, now in (("local_1", 105.0), ("local_2", 129.0)):
            clock.monotonic = lambda: now
            current = dict(hint, turn_id=tid)
            if tid == "local_2":
                assert prepare_voice_audio(service, dict(current, pcm="AA==", offset=0, final=True))["matched"]
            repeated = submit_voice_turn(service, current)
            assert repeated["text"] == approved["text"]
            stream = speak(service, dict(current, speech_for=tid, text=repeated["text"]))
            assert isinstance(stream, StreamingResponse)
            assert stream.headers["X-Eva-Buffered-Audio"] == "1"
            assert "X-Eva-PCM-Frame-Ms" not in stream.headers
            assert len(asyncio.run(consume(stream))) == 228
            assert turns.last_clip and turns.last_clip[1] == 130.0
            assert turns.reader is output and not output.stop.is_set()
            assert output.idle_since == pytest.approx(now + 227 / 24000)
        assert not warmups
        clock.monotonic = lambda: 130.0
        assert prepare_voice_audio(service, dict(hint, turn_id="local_3", pcm="AA==", offset=0, final=True))["matched"]
        assert turns.last_clip is None
        assert warmups == ["local_3"]
    with pytest.raises(InactiveTurn):
        submit_voice_turn(service, hint)
    assert handler.call_count == 1
