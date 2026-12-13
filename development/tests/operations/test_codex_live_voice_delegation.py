"""Live voice handoff races using synthetic sessions, speaker checks and Core."""

from threading import Event, Thread
from time import monotonic
from unittest.mock import Mock

import pytest

from eva.operations import voice_speaker_routing as routing
from eva.operations.appliance_realtime_voice import CodexVoiceCall, _CURRENT_CODEX_VOICE_CALL
from tests.api.test_appliance_wizard import _service


@pytest.fixture
def service(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    monkeypatch.setattr(svc, "_try_core_conversation_turn", Mock(return_value=("Bevestigd.", None)))
    monkeypatch.setattr(svc, "_find_realtime_api_key", lambda name: None)
    monkeypatch.setattr(svc, "_fast_realtime_stage_snapshot", lambda state: {})
    monkeypatch.setattr(svc, "_load_state", lambda: {"living": {"guest_mode": getattr(svc, "shield", False)}})
    monkeypatch.setattr(routing, "_is_biometric_shield_active", lambda _: False)
    monkeypatch.setattr(svc._realtime_hub, "negotiate_openai_or_codex_webrtc",
        lambda **kw: {"backend": "chatgpt_codex_webrtc", "session_id": kw["client_id"] + "-session"})
    monkeypatch.setattr(svc, 'shield', False, raising=False)
    return svc


def start(service, *, client="wall", live=True, direction="sendrecv"):
    offer = f"v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na={direction}\r\n"
    response = service.start_realtime_webrtc_session({
        "offer_sdp": offer, "for_live_call": live, "client_id": client,
    })
    return CodexVoiceCall(response["session_id"], lambda: None)


def delegate(service, call, text="Wat staat er in de agenda?"):
    token = _CURRENT_CODEX_VOICE_CALL.set(call)
    try:
        return service._execute_codex_voice_delegation(text)
    finally:
        _CURRENT_CODEX_VOICE_CALL.reset(token)


def speaker(service, client="wall", *, pct=89, **changes):
    return routing.record_live_speaker_match(service, {
        "status": "household_voice_candidate", "member_id": "owner-test",
        "display_name": "Test", "similarity_pct": pct, **changes,
    }, client_id=client, started_at=monotonic())


def first_wait(service, call, monkeypatch):
    waiting = Event()
    original = routing._SPEAKER_CHANGED.wait

    def observe(timeout):
        waiting.set()
        return original(timeout)

    monkeypatch.setattr(routing._SPEAKER_CHANGED, "wait", observe)
    results = []
    worker = Thread(target=lambda: results.append(delegate(service, call)))
    worker.start()
    assert waiting.wait(2)
    return worker, results


@pytest.mark.parametrize(("live", "direction"), [
    (False, "sendrecv"), ("false", "sendrecv"), (True, "recvonly"), (True, "inactive"),
])
def test_output_only_session_cannot_delegate_or_use_speaker(service, live, direction):
    speaker(service)
    call = start(service, live=live, direction=direction)
    assert "niet actief" in delegate(service, call)
    assert not service._stage_broadcast_events
    service._try_core_conversation_turn.assert_not_called()


def test_known_speaker_and_repeat_do_not_wait_or_repeat_core_when_confidence_changes(service, monkeypatch):
    speaker(service)
    call = start(service)
    monkeypatch.setattr(routing._SPEAKER_CHANGED, "wait", lambda *_: pytest.fail("unnecessary wait"))
    assert delegate(service, call) == "Bevestigd."
    speaker(service, pct=85)
    assert delegate(service, call) == "Bevestigd."
    service._try_core_conversation_turn.assert_called_once()
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}
    assert not service._stage_broadcast_events


@pytest.mark.parametrize("event", ["late", "pending", "guest", "mismatch", "declined", "other"])
def test_first_turn_rechecks_same_client_match_after_wait(service, monkeypatch, event):
    call = start(service)
    if event == "pending":
        service._voice_check_inflight = Event()
    worker, replies = first_wait(service, call, monkeypatch)
    if event == "guest":
        service.shield = True
    if event == "mismatch":
        speaker(service, "another")
    elif event == "declined":
        speaker(service, matched=False)
    elif event == "other":
        speaker(service, member_id="unassigned", display_name="")
    else:
        speaker(service)
    if event == "pending":
        service._voice_check_inflight.set()
    worker.join(2)
    assert replies == ["Bevestigd."]
    service._try_core_conversation_turn.assert_called_once()
    expected = "owner" if event in {"late", "pending"} else "guest"
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": expected}
    assert not service._stage_broadcast_events


def test_stopping_while_waiting_does_not_dispatch_even_as_guest(service, monkeypatch):
    call = start(service)
    worker, replies = first_wait(service, call, monkeypatch)
    service.stop_realtime_voice_session({"session_id": call.session_id})
    speaker(service)
    worker.join(2)
    assert len(replies) == 1 and "Bevestigd." not in replies[0]
    service._try_core_conversation_turn.assert_not_called()


def test_revoking_live_lease_while_waiting_prevents_action(service, monkeypatch):
    revoked = Event()

    def check():
        if revoked.is_set():
            raise RuntimeError("closed")

    call = CodexVoiceCall(start(service).session_id, check)
    worker, replies = first_wait(service, call, monkeypatch)
    revoked.set()
    speaker(service)
    worker.join(2)
    assert len(replies) == 1 and "Bevestigd." not in replies[0]
    service._try_core_conversation_turn.assert_not_called()


def test_unresolved_check_does_not_inherit_owner(service, monkeypatch):
    speaker(service)
    call = start(service)
    service._voice_check_inflight = Event()
    monkeypatch.setattr(routing, "_FIRST_PROBE_WAIT_S", 0.02)
    assert delegate(service, call) == "Bevestigd."
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "guest"}


def test_shield_enabled_during_core_does_not_share_late_reply(service):
    speaker(service)
    call = start(service)

    def complete(*args, **kwargs):
        service.shield = True
        return "Private reply", None

    service._try_core_conversation_turn.side_effect = complete
    assert "veilig delen" in delegate(service, call)
    assert not service._stage_broadcast_events


@pytest.mark.parametrize("size", [970, 1000, 1800])
def test_long_voice_request_is_passed_whole_after_speaker_annotation(service, size):
    speaker(service)
    call = start(service)
    text = ("x" * (size - 12)) + " niet sturen"
    assert delegate(service, call, text) == "Bevestigd."
    service._try_core_conversation_turn.assert_called_once()
    assert service._try_core_conversation_turn.call_args.args[0].endswith(text)


@pytest.mark.parametrize("text", ["x" * 1801, "🎶" * 1025, "🎶" * 1020])
def test_no_half_command_even_after_speaker_annotation(service, text):
    speaker(service)
    call = start(service)
    result = delegate(service, call, text)
    assert "korter" in result and "niets verstuurd" in result
    service._try_core_conversation_turn.assert_not_called()
    assert not service._stage_broadcast_events


def test_probe_already_running_when_switching_clients_replaces_stale_match(service):
    speaker(service, "another")
    started = monotonic()
    call = start(service)
    assert routing.record_live_speaker_match(service,
        {"status": "household_voice_candidate", "member_id": "owner-test"},
        client_id="wall", started_at=started)
    assert delegate(service, call) == "Bevestigd."
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}


def test_pre_stop_probe_cannot_return_with_a_new_binding(service):
    call = start(service)
    started = monotonic()
    service.stop_realtime_voice_session({"session_id": call.session_id})
    start(service)
    assert not routing.record_live_speaker_match(service,
        {"status": "household_voice_candidate", "member_id": "owner-test"},
        client_id="wall", started_at=started)


def test_only_the_complete_fresh_request_is_used_when_history_is_large(service):
    speaker(service)
    call = start(service)
    question = "Wanneer gaat de zon onder?"
    assert delegate(service, call, question + "\n[Eerder in dit lopende spraakgesprek: " + "x"*1900) == "Bevestigd."
    assert service._try_core_conversation_turn.call_args.args[0].endswith(question)


def test_lease_is_not_enough_during_negotiation(service, monkeypatch):
    def negotiate(**kwargs):
        call = CodexVoiceCall("new-slot", lambda: None)
        assert "niet actief" in delegate(service, call)
        return {"session_id": call.session_id, "backend": "chatgpt_codex_webrtc"}

    monkeypatch.setattr(service._realtime_hub, "negotiate_openai_or_codex_webrtc", negotiate)
    start(service)
    service._try_core_conversation_turn.assert_not_called()


def test_unresolved_speaker_check_on_second_turn_never_reuses_owner(service):
    speaker(service)
    call = start(service)
    assert delegate(service, call, "Eerste vraag") == "Bevestigd."
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}
    service._voice_check_inflight = Event()
    assert delegate(service, call, "Tweede vraag") == "Bevestigd."
    service._try_core_conversation_turn.assert_called_with("Tweede vraag", audience_mode="guest")


def test_speaker_check_pending_when_private_answer_arrives_blocks_playback(service):
    speaker(service)
    call = start(service)

    def complete(*args, **kwargs):
        assert kwargs["audience_mode"] == "owner"
        service._voice_check_inflight = Event()
        return "Private reply", None

    service._try_core_conversation_turn.side_effect = complete
    assert "veilig delen" in delegate(service, call)
    service._try_core_conversation_turn.assert_called_once()
    assert not service._stage_broadcast_events


def test_replacement_check_while_waiting_does_not_inherit_owner(service, monkeypatch):
    speaker(service)
    first = service._voice_check_inflight = Event()

    def replace_check(timeout):
        first.set()
        service._voice_check_inflight = Event()
        return True

    monkeypatch.setattr(first, "wait", replace_check)
    assert service._recent_live_speaker_match() is None


def test_new_check_during_audience_lookup_closes_owner_route(service, monkeypatch):
    speaker(service)
    call = start(service)

    def resolve(*args, **kwargs):
        service._voice_check_inflight = Event()
        return "owner", None

    monkeypatch.setattr(service, "_resolve_living_turn_audience", resolve)
    assert delegate(service, call, "Vraag") == "Bevestigd."
    service._try_core_conversation_turn.assert_called_with("Vraag", audience_mode="guest")
