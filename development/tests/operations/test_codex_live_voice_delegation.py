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
    monkeypatch.setattr(svc, "_read_household_view", lambda: {"members": [
        {"member_id": "owner-test", "display_name": "Test", "role": "gezinshoofd", "status": "active"},
    ]})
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


def test_second_turn_waits_for_current_verification_without_reusing_previous_identity(service, monkeypatch):
    speaker(service)
    call = start(service)
    assert delegate(service, call, "Eerste vraag") == "Bevestigd."
    event, stamp = routing.begin_speaker_probe(service)
    worker, replies = first_wait(service, call, monkeypatch)
    assert service._try_core_conversation_turn.call_count == 1
    assert routing.record_live_speaker_match(service, {
        "status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Nieuw",
    }, started_at=stamp, client_id="wall")
    routing.finish_speaker_probe(service, event)
    worker.join(2)
    assert replies == ["Bevestigd."]
    assert service._try_core_conversation_turn.call_count == 2
    latest = service._try_core_conversation_turn.call_args
    assert latest.kwargs == {"audience_mode": "owner"} and "Nieuw" in latest.args[0]


def test_followup_after_missing_sample_gets_a_new_chance_without_replaying_guest_work(
    service, monkeypatch, capsys,
):
    call = start(service, client="displayfixture")
    with monkeypatch.context() as local:
        local.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
        assert delegate(service, call, "Synthetische eerste opdracht") == "Bevestigd."
    logs = capsys.readouterr().out
    assert "reason=no_sample" in logs
    assert "Synthetische" not in logs and "displayfixture" not in logs
    service._try_core_conversation_turn.assert_called_once_with("Synthetische eerste opdracht", audience_mode="guest")
    worker, replies = first_wait(service, call, monkeypatch)
    speaker(service, client="displayfixture")
    worker.join(2)
    assert replies == ["Bevestigd."]
    calls = service._try_core_conversation_turn.call_args_list
    assert len(calls) == 2 and calls[1].kwargs == {"audience_mode": "owner"}
    assert "Synthetische" not in calls[1].args[0]


def test_late_check_gets_its_own_budget_but_replacements_cannot_extend_it(service, monkeypatch):
    from types import SimpleNamespace
    call = start(service)
    now = [1.0]
    waits = []
    def advance(timeout):
        assert len(waits) < 7
        waits.append(timeout)
        now[0] += 0.3
        service._voice_check_inflight = routing._SpeakerProbe()
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(routing._SPEAKER_CHANGED, "wait", advance)
    assert routing._sample_unavailable(service, call.session_id) == "probe_timeout"
    assert waits[:2] == pytest.approx([routing._FIRST_SAMPLE_GRACE_S, routing._FIRST_PROBE_WAIT_S])
    assert len(waits) < 8


def test_timed_out_verification_never_restores_the_prior_identity(service, monkeypatch, capsys):
    speaker(service)
    call = start(service)
    event, _ = routing.begin_speaker_probe(service)
    monkeypatch.setattr(routing, "_FIRST_PROBE_WAIT_S", 0)
    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    delegate(service, call, "Eerste")
    assert "reason=probe_timeout" in capsys.readouterr().out
    routing.finish_speaker_probe(service, event)
    delegate(service, call, "Tweede")
    assert [c.kwargs for c in service._try_core_conversation_turn.call_args_list] == [
        {"audience_mode": "guest"}, {"audience_mode": "guest"}]
    speaker(service)
    delegate(service, call, "Derde")
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}


def test_inconclusive_check_finished_before_dispatch_blocks_old_speaker_and_snapshot(
    service, monkeypatch, capsys,
):
    speaker(service)
    call = start(service)
    old, older = routing.begin_speaker_probe(service)
    latest, _ = routing.begin_speaker_probe(service)
    routing.finish_speaker_probe(service, latest)  # No speech, not a match.
    assert not routing.record_live_speaker_match(
        service, {"status": "unknown_voice"}, client_id="wall", started_at=older,
    )
    routing.finish_speaker_probe(service, old)
    assert routing.voice_session_snapshot(service, {}, "wall")["household"]["guest_mode_active"]
    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    delegate(service, call)
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "guest"}
    assert "reason=probe_no_result" in capsys.readouterr().out


def test_only_current_probe_can_commit_presence_and_failure_clears_previous_access(service, monkeypatch):
    class Presence(dict):
        commit_presence = Mock()
    speaker(service)
    call = start(service)
    old, older = routing.begin_speaker_probe(service)
    new, newer = routing.begin_speaker_probe(service)
    sample = Presence(status="household_voice_candidate", member_id="owner-test")
    assert not routing.record_live_speaker_match(service, sample, client_id="wall", started_at=older)
    sample.commit_presence.assert_not_called()
    routing.finish_speaker_probe(service, old)
    assert service._voice_check_inflight is new
    sample.commit_presence.side_effect = RuntimeError("private detail")
    assert not routing.record_live_speaker_match(service, sample, client_id="wall", started_at=newer)
    sample.commit_presence.assert_called_once_with()
    routing.finish_speaker_probe(service, new)
    assert not routing.record_live_speaker_match(service, sample, client_id="wall", started_at=older)
    sample.commit_presence.assert_called_once()
    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    delegate(service, call)
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "guest"}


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


def test_new_question_waits_for_monitor_even_before_its_request_arrives(service, monkeypatch):
    speaker(service)
    call = start(service)
    assert delegate(service, call, "Eerste vraag") == "Bevestigd."
    worker, replies = first_wait(service, call, monkeypatch)
    assert service._try_core_conversation_turn.call_count == 1
    speaker(service, display_name="Nieuw")
    worker.join(2)
    assert replies == ["Bevestigd."]
    latest = service._try_core_conversation_turn.call_args
    assert latest.kwargs == {"audience_mode": "owner"} and "Nieuw" in latest.args[0]
    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    delegate(service, call, "Volgende vraag zonder meting")
    service._try_core_conversation_turn.assert_called_with("Volgende vraag zonder meting", audience_mode="guest")


def test_answer_without_delegation_expires_even_an_unused_or_pending_match(service, monkeypatch):
    speaker(service)
    call = start(service)
    stamp = monotonic()
    routing.finish_speaker_turn(service, call.session_id)
    routing.record_live_speaker_match(service, {
        "status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test",
    }, started_at=stamp, client_id="wall")
    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    delegate(service, call, "Nieuwe vraag")
    service._try_core_conversation_turn.assert_called_once_with("Nieuwe vraag", audience_mode="guest")
    speaker(service)
    delegate(service, call, "Verse meting")
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}


def test_match_replaced_during_shield_lookup_does_not_change_request_owner(service, monkeypatch):
    speaker(service)
    call = start(service)
    def replace_match():
        speaker(service, display_name="Ander", member_id="owner-other")
        return {}
    monkeypatch.setattr(service, "_load_state", replace_match)
    delegate(service, call, "Nieuwe vraag")
    service._try_core_conversation_turn.assert_called_once_with("Nieuwe vraag", audience_mode="guest")


def test_delayed_end_cannot_expire_another_turn_or_reuse_retired_speech(service, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    call = start(service)
    sid = call.session_id
    for index in range(1, 4):
        turn = f"{sid}:input_{index}"
        assert routing.record_live_speaker_match(service, {
            "status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test",
        }, started_at=monotonic(), client_id="wall", speaker_turn=turn)
        routing.finish_speaker_turn(service, sid, input_id=f"input_{index-1}")
        delegate(service, replace(call, speaker_turn=turn), f"Vraag {index}")
        assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}
    routing.finish_speaker_turn(service, sid, input_id="input_3")
    delegate(service, replace(call, speaker_turn=f"{sid}:input_3"), "Vier")
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "guest"}
    delegate(service, call, "Zonder identificatie")
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "guest"}


def test_bound_household_tie_keeps_call_without_dispatch_or_reusing_authority(service):
    from dataclasses import replace

    class Probe(dict):
        commit_presence = Mock()

    call = start(service)
    call.extensions["core_turns"] = object()

    def turn(key, data):
        bound = replace(call, speaker_turn=f"{call.session_id}:{key}")
        routing.record_live_speaker_match(service, data, client_id="wall", started_at=monotonic(),
                                           speaker_turn=bound.speaker_turn)
        try:
            return delegate(service, bound, key)
        finally:
            routing.finish_speaker_turn(service, call.session_id, input_id=key)

    owner = {"status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test"}
    tie = Probe(status="unknown_voice", reason="ambiguous_household")
    assert turn("begin", owner) == "Bevestigd."
    assert "twijfel" in turn("herhaal", tie)
    tie.commit_presence.assert_not_called()
    assert service._recent_live_speaker_match() is None
    assert service._try_core_conversation_turn.call_count == 1
    assert turn("vervolg", owner) == "Bevestigd."
    calls = service._try_core_conversation_turn.call_args_list
    assert [c.kwargs for c in calls] == [{"audience_mode": "owner"}] * 2
    from eva.application.direct_contact import after_unbound_turn
    assert "[Stemherkenning:" in calls[-1].args[0]
    assert after_unbound_turn(calls[-1].args[0])
    assert "twijfel" in turn("twijfel", tie)
    assert "twijfel" in turn("opnieuw", tie)
    assert "nog eens" in turn("stil", {"status": "no_speech"})
    assert "twijfel" in turn("wederom", tie)
    tie.commit_presence.assert_not_called()
    assert len(calls) == 2
    assert service._recent_live_speaker_match() is None
    assert turn("bevestigd", owner) == "Bevestigd."
    assert [c.kwargs for c in calls] == [{"audience_mode": "owner"}] * 3
    assert after_unbound_turn(calls[-1].args[0])


def test_rebinding_the_same_session_cannot_replay_finished_speaker_authority(service, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    call = start(service)
    tag = f"{call.session_id}:first"
    assert routing.record_live_speaker_match(service, {
        "status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test",
    }, started_at=monotonic(), client_id="wall", speaker_turn=tag)
    assert delegate(service, replace(call, speaker_turn=tag), "Begin") == "Bevestigd."
    routing.finish_speaker_turn(service, call.session_id, input_id="first")

    # A replacement connection can arrive before teardown of the old one.
    replacement = start(service)
    assert replacement.session_id == call.session_id
    delegate(service, replace(replacement, speaker_turn=tag), "Andere vraag")
    calls = service._try_core_conversation_turn.call_args_list
    assert [c.kwargs for c in calls] == [{"audience_mode": "owner"}, {"audience_mode": "guest"}]
    assert "[Stemherkenning:" not in calls[-1].args[0]


@pytest.mark.parametrize("reuse_id", [True, False])
def test_probe_started_before_reconnection_cannot_authorize_the_replacement(service, monkeypatch, reuse_id):
    from dataclasses import replace

    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    original = start(service)
    tag = f"{original.session_id}:first"
    event, stamp = routing.begin_speaker_probe(service)
    try:
        if not reuse_id:
            monkeypatch.setattr(service._realtime_hub, "negotiate_openai_or_codex_webrtc",
                                lambda **kw: {"backend": "chatgpt_codex_webrtc", "session_id": "new-session"})
        replacement = start(service)
        assert (replacement.session_id == original.session_id) is reuse_id
        accepted = routing.record_live_speaker_match(service, {
            "status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test",
        }, client_id="wall", speaker_turn=tag, started_at=stamp)
    finally:
        routing.finish_speaker_probe(service, event)
    if reuse_id:
        assert not accepted
        replacement = replace(replacement, speaker_turn=tag)
    # A legacy call without an input tag can consume a wake probe only,
    # never the preceding connection's input, even on the same microphone.
    delegate(service, replacement, "Andere vraag")
    service._try_core_conversation_turn.assert_called_once()
    request = service._try_core_conversation_turn.call_args
    assert request.kwargs == {"audience_mode": "guest"}
    assert "[Stemherkenning:" not in request.args[0]


@pytest.mark.parametrize("event", ["unknown", "session", "client", "reconnect", "expired"])
def test_guest_route_resumes_after_uncertainty_window_breaks(service, monkeypatch, event):
    from dataclasses import replace
    from types import SimpleNamespace

    clock = Mock(return_value=monotonic())
    initial = clock.return_value
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=clock))
    call = start(service)
    call.extensions["core_turns"] = object()
    client = "wall"

    def turn(key, sample):
        sid = call.session_id
        bound = replace(call, speaker_turn=f"{sid}:{key}")
        routing.record_live_speaker_match(service, sample, client_id=client, started_at=clock(),
                                          speaker_turn=bound.speaker_turn)
        try:
            return delegate(service, bound, key)
        finally:
            routing.finish_speaker_turn(service, sid, input_id=key)

    owner = {"status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test"}
    tie = {"status": "unknown_voice", "reason": "ambiguous_household"}
    assert turn("begin", owner) == "Bevestigd."
    clock.return_value = initial + 1
    assert "twijfel" in turn("herhaal", tie)
    if event == "expired":
        clock.return_value = initial + 30
        assert "nog eens" in turn("stil", {"status": "no_speech"})
        clock.return_value = initial + 35
        assert "twijfel" in turn("grens", tie)
        clock.return_value = initial + 35.01
    elif event != "unknown":
        if event == "reconnect":
            routing.clear_live_speaker_match(service, session_id=call.session_id)
        elif event == "session":
            call = replace(call, session_id="second-session")
        else:
            client = "other"
        routing.bind_live_call_client(service, session_id=call.session_id, client_id=client)
    assert turn("bezoek", {"status": "unknown_voice"} if event == "unknown" else tie) == "Bevestigd."
    calls = service._try_core_conversation_turn.call_args_list
    assert [c.kwargs for c in calls] == [{"audience_mode": "owner"}, {"audience_mode": "guest"}]
    assert "Test" not in calls[-1].args[0] and "[Stemherkenning:" not in calls[-1].args[0]


@pytest.mark.parametrize("reason", ["f0_pitch_mismatch", "unvoiced_silero_speech", ""])
def test_contradictory_or_weak_voice_never_keeps_a_previous_person(service, reason):
    from dataclasses import replace

    call = start(service)
    call.extensions["core_turns"] = object()
    sid = call.session_id
    for key, sample in [
        ("one", {"status": "household_voice_candidate", "member_id": "owner-test"}),
        ("two", {"status": "unknown_voice", "reason": reason}),
    ]:
        token = f"{sid}:{key}"
        routing.record_live_speaker_match(service, sample, client_id="wall", started_at=monotonic(), speaker_turn=token)
        delegate(service, replace(call, speaker_turn=token), key)
    assert [c.kwargs["audience_mode"] for c in service._try_core_conversation_turn.call_args_list] == ["owner", "guest"]


def test_silent_wall_sample_never_starts_another_conversation(service, monkeypatch):
    from dataclasses import replace
    from eva.application.direct_contact import after_unbound_turn

    call = start(service)
    call.extensions["core_turns"] = object()

    def turn(key, data):
        bound = replace(call, speaker_turn=f"{call.session_id}:{key}")
        event, stamp = routing.begin_speaker_probe(service)
        try:
            routing.record_live_speaker_match(service, data, client_id="wall", started_at=stamp,
                                              speaker_turn=bound.speaker_turn)
        finally:
            routing.finish_speaker_probe(service, event)
        try:
            return delegate(service, bound, key)
        finally:
            routing.finish_speaker_turn(service, call.session_id, input_id=key)

    owner = {"status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test"}
    assert turn("begin", owner) == "Bevestigd."
    waits = []
    original = routing._SPEAKER_CHANGED.wait

    def track(timeout):
        waits.append(timeout)
        return original(timeout)

    monkeypatch.setattr(routing._SPEAKER_CHANGED, "wait", track)
    for key in ("stil", "ruis"):
        result = turn(key, {"status": "no_speech", "reason": "silero_vad_no_speech"})
        assert service._try_core_conversation_turn.call_count == 1, (waits, result)
        assert not waits
        assert "nog eens" in result
        assert service._recent_live_speaker_match() is None
    assert turn("vervolg", owner) == "Bevestigd."
    calls = service._try_core_conversation_turn.call_args_list
    assert [c.kwargs for c in calls] == [{"audience_mode": "owner"}] * 2
    assert after_unbound_turn(calls[-1].args[0])
    assert turn("bezoek", {"status": "unknown_voice"}) == "Bevestigd."
    assert calls[-1].kwargs == {"audience_mode": "guest"}


@pytest.mark.parametrize("late", [False, True])
def test_silent_input_does_not_dispatch_when_another_turn_overtakes_it(service, late):
    from dataclasses import replace

    call = start(service)
    call.extensions["core_turns"] = object()
    sid = call.session_id
    silent = replace(call, speaker_turn=f"{sid}:first")
    later = replace(call, speaker_turn=f"{sid}:second")
    stamp = monotonic()

    def silence():
        routing.record_live_speaker_match(service, {"status": "no_speech"}, client_id="wall",
                                          started_at=stamp, speaker_turn=silent.speaker_turn)

    if not late:
        silence()
    routing.record_live_speaker_match(service, {
        "status": "household_voice_candidate", "member_id": "owner-test",
    }, started_at=monotonic(), client_id="wall", speaker_turn=later.speaker_turn)
    if late:
        silence()
    assert "nog eens" in delegate(service, silent)
    service._try_core_conversation_turn.assert_not_called()
    routing.finish_speaker_turn(service, sid, input_id="first")
    assert not service._voice_sample_gates[sid].inconclusive
    assert delegate(service, later) == "Bevestigd."
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}


def test_unfinished_probe_overflow_requires_a_new_call(service):
    from dataclasses import replace

    call = start(service)
    call.extensions["core_turns"] = object()
    sid = call.session_id
    gate = service._voice_sample_gates[sid]
    for i in range(513):
        gate.reject_input(f"{sid}:t{i}")
    assert len(gate.inconclusive) == 512
    routing.finish_speaker_turn(service, sid, input_id="t0")
    assert "nieuw spraakgesprek" in delegate(service, replace(call, speaker_turn=f"{sid}:t512"))
    service._try_core_conversation_turn.assert_not_called()
    routing.clear_live_speaker_match(service, session_id=sid)
    assert sid not in service._voice_sample_gates

@pytest.mark.parametrize("stamp, age, allowed", [
    (111.11, 35., True), (111.11, 35.001, False), (111.11, -1., False),
    (float("nan"), 1., False), (float("inf"), 1., False),
])
def test_speaker_match_uses_same_inclusive_deadline(service, monkeypatch, stamp, age, allowed):
    monkeypatch.setattr(routing, "time", Mock(monotonic=Mock(return_value=111.11 + age)))
    service._latest_live_speaker_match = (stamp, {"status": "household_voice_candidate"})
    assert (service._recent_live_speaker_match(max_age_s=35.) is not None) is allowed


def test_reconnecting_with_a_new_session_cannot_claim_the_same_wake(service, monkeypatch):
    monkeypatch.setattr(routing, "_FIRST_SAMPLE_GRACE_S", 0)
    assert speaker(service)
    first = start(service)
    assert delegate(service, first, "Wat is mijn planning?") == "Bevestigd."
    routing.bind_live_call_client(service, session_id="wall-reconnected", client_id="wall")
    second = CodexVoiceCall("wall-reconnected", lambda: None)
    assert delegate(service, second, "Wat is mijn planning?") == "Bevestigd."
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "guest"}
    assert speaker(service)
    assert delegate(service, second, "En mijn agenda?") == "Bevestigd."
    assert service._try_core_conversation_turn.call_args.kwargs == {"audience_mode": "owner"}


def test_rebinding_session_id_does_not_replay_an_earlier_private_answer(service):
    service._try_core_conversation_turn.side_effect = [("Vorige afspraak", None), ("Andere afspraak", None)]
    first = start(service)
    assert speaker(service)
    assert delegate(service, first) == "Vorige afspraak"
    second = start(service)
    assert second.session_id == first.session_id and speaker(service)
    assert delegate(service, second) == "Andere afspraak"
    assert service._try_core_conversation_turn.call_count == 2


def test_disconnection_during_speaker_lookup_blocks_submission(service):
    from eva.operations.spoken_continuation import DISCONNECTED

    call = start(service)
    closed = Event()

    def prepare(*args, **kwargs):
        closed.set()
        return "Zet de verwarming lager", "owner", None

    token = DISCONNECTED.set(closed)
    try:
        assert routing.live_codex_reply(service, call, "Zet de verwarming lager", prepare, timeout=1) != "Bevestigd."
    finally:
        DISCONNECTED.reset(token)
    service._try_core_conversation_turn.assert_not_called()


def test_teardown_drops_cached_words_and_answers_even_without_another_turn(service):
    speaker(service)
    call = start(service)
    assert delegate(service, call, "Hoe laat begint de afspraak?") == "Bevestigd."
    assert service._voice_core_recent
    assert "afspraak" not in repr(service._voice_core_recent)
    routing.clear_live_speaker_match(service, session_id=call.session_id)
    assert not service._voice_core_recent


def test_unconfirmed_monitor_never_returns_a_stale_identity(service, capsys):
    candidate = {"status": "unknown_voice", "reason": "untrusted diagnostic",
                 "member_id": "owner-test", "display_name": "Test", "similarity_pct": 73}
    assert routing.wall_monitor_result(service, candidate, True) == {"ok": True, "match": {"status": "unknown_voice"}}
    line = capsys.readouterr().out
    assert "reason=no_confident_match" in line and "untrusted diagnostic" not in line and "owner-test" not in line


@pytest.mark.parametrize("guest", [True, False])
@pytest.mark.parametrize("question", ["Welke lampen staan er aan?", "Hoe warm is het in huis?", "Wat is de temperatuur?"])
def test_home_read_needs_the_current_bound_owner(service, monkeypatch, guest, question):
    from dataclasses import replace
    from types import SimpleNamespace
    from eva.operations.display_speech import GuestReply

    call = start(service)
    call.extensions["core_turns"] = SimpleNamespace(server_audio=True, surface="")
    call = replace(call, speaker_turn=f"{call.session_id}:u1")
    read = Mock(return_value="Meetwaarde")
    monkeypatch.setattr(service._fastpath, "verified_home_read", read)
    service.shield = guest
    event, stamp = routing.begin_speaker_probe(service)
    try:
        routing.record_live_speaker_match(service, {
            "status": "household_voice_candidate", "member_id": "owner-test",
            "display_name": "Test", "similarity_pct": 89,
        }, client_id="wall", started_at=stamp, speaker_turn=call.speaker_turn)
    finally:
        routing.finish_speaker_probe(service, event)
    answer = delegate(service, call, question)
    if guest or "lampen" not in question:
        assert isinstance(answer, GuestReply) == guest
        read.assert_not_called()
        service._try_core_conversation_turn.assert_called_once()
        request = service._try_core_conversation_turn.call_args
        assert request.kwargs["audience_mode"] == ("guest" if guest else "owner")
        assert request.args[0].endswith(question)
    else:
        assert answer == "Meetwaarde"
        read.assert_called_once_with(question)
        service._try_core_conversation_turn.assert_not_called()


@pytest.mark.parametrize("question", ["Is de plattegrond gelukt?", "Hoe ver ben je?"])
@pytest.mark.parametrize("event", [
    "hit", "miss", "guest", "visual", "no_pcm", "compound", "local_miss", "shield", "shield_on_miss", "new_probe", "lease_lost",
])
def test_final_task_question_uses_one_conversation_turn_and_rechecks_before_delivery(service, monkeypatch, event, question):
    from dataclasses import replace
    from threading import Lock
    from types import SimpleNamespace
    from eva.operations import voice_core_session
    from eva.operations.appliance_core_reply import PrivateTask

    revoked = Event()

    def lease():
        if revoked.is_set():
            raise RuntimeError("lease lost")

    call = start(service)
    tid = "local_1" if event == "local_miss" else "v3_1"
    call = replace(call, speaker_turn=f"{call.session_id}:{tid}", show_on_wall=event == "visual", _check_live=lease)
    turns = SimpleNamespace(server_audio=True, server_pcm=event != "no_pcm", surface="", current=tid, lock=Lock())
    call.extensions["core_turns"] = turns
    service.shield = event == "guest"
    assert routing.record_live_speaker_match(service, {
        "status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Test",
        "similarity_pct": 89,
    }, client_id="wall", started_at=monotonic(), speaker_turn=call.speaker_turn)
    build = Mock(wraps=routing.sanitize_speaker_display_name)
    monkeypatch.setattr(routing, "sanitize_speaker_display_name", build)
    monkeypatch.setattr(routing._SPEAKER_CHANGED, "wait", lambda *_: pytest.fail("unexpected speaker wait"))
    home = Mock(return_value=None)
    monkeypatch.setattr(service._fastpath, "verified_home_read", home)

    def respond(prompt, *, audience_mode):
        if event in {"shield", "shield_on_miss"}:
            service.shield = True
        if event == "new_probe":
            routing.begin_speaker_probe(service)
        if event == "lease_lost":
            revoked.set()
        if event in {"miss", "shield_on_miss", "guest", "visual", "compound"}:
            return "Geen resultaat.", None
        return PrivateTask("Taakresultaat."), None

    service._try_core_conversation_turn.side_effect = respond
    lookup = Mock(side_effect=AssertionError("a final turn cannot bypass conversation history"))
    monkeypatch.setattr(voice_core_session, "read_spoken_task", lookup)
    if event == "compound":
        question += " En zet de lamp aan."
    answer = delegate(service, call, question)
    assert build.call_count == (0 if event == "guest" else 1)
    lookup.assert_not_called()
    service._try_core_conversation_turn.assert_called_once()
    sent = service._try_core_conversation_turn.call_args
    assert sent.kwargs["audience_mode"] == ("guest" if event == "guest" else "owner")
    assert sent.args[0].endswith(question)
    assert ("[Stemherkenning:" in sent.args[0]) == (event != "guest")
    assert home.call_count == int(event == "compound")
    if event in {"hit", "no_pcm", "local_miss"}:
        assert isinstance(answer, PrivateTask) and answer == "Taakresultaat."
    else:
        assert "Taakresultaat" not in answer
