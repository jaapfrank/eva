"""One Android microphone lease with separate private and guest conversations."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

from eva.adapters.local_tokenizer import native_text
from eva.application.direct_contact import after_unbound_turn
from eva.application.outcome_learning import previous_exchange
from eva.bootstrap import room_facts
from eva.operations import appliance_realtime_voice as voice
from eva.operations.voice_core_session import microphone, submit_voice_turn
from eva.operations.voice_speaker_routing import live_codex_reply
from tests.bootstrap import test_native_dialogue as dialogue
from tests.model.test_screen_subject import spoken
from tests.operations import test_voice_core_session as sessions
from tests.operations.test_screen_dialogue_continuity import offline_dialogue

case = dialogue.case
screen = sessions.call


def test_returning_owner_keeps_subject_but_not_approval_across_other_speakers(screen, case, monkeypatch, tmp_path):
    service, request, _ = screen
    _, turns = microphone(service._realtime_hub, request)
    turns.bind_speaker_turn = turns.server_audio = True
    service.private_pocket_handoff = None
    service._foreground_work = Mock()
    prompts = offline_dialogue(case, tmp_path, monkeypatch, {
        "turn:0": "Wil je meer over dit apparaat weten?",
        "turn:2": "Welke informatie bedoel je?",
    })
    matches = Mock(return_value=[{"model": "Alba AVR-21", "platform": "receiver"}])
    station = SimpleNamespace(_device_context=SimpleNamespace(device_matches=matches),
                              _principal_in_allowlist=lambda _: True, available_for=lambda _: True)
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    owner_turns, other_turns = [], []

    def core(text, *, audience_mode, member_id=None):
        if audience_mode != "owner":
            other_turns.append((audience_mode, member_id, text))
            return "Aparte beurt.", None
        turn = replace(spoken(len(owner_turns), "Voorbeeld."), text=text)
        owner_turns.append(turn)
        return case.run(turn).text, None

    service._try_core_conversation_turn = core

    def say(i, role, words, member=None):
        # Substitute only speaker recognition. Use the Android endpoint and the
        # actual speaker label, live delivery, boundary and private core route.
        def prepare(_, text, **kwargs):
            if role == "guest":
                return text, role, None
            label = "Proeflid" if member else "Testpersoon"
            return native_text().voice_prompt(text, member or role, role, bool(member), label, 87), role, member

        def execute(text):
            return live_codex_reply(service, voice.current_codex_voice_call(), text, prepare, timeout=15)

        service._execute_codex_voice_delegation = execute
        payload = dict(request, turn_id=f"turn_{i}", transcript=words)
        return submit_voice_turn(service, payload)["text"]

    assert say(1, "owner", "Een Alba versterker.") == "Wil je meer over dit apparaat weten?"
    assert say(2, "guest", "Een gastenradio.") == "Aparte beurt."
    assert say(3, "household_member", "Een andere versterker.", "member-b") == "Aparte beurt."
    assert say(4, "owner", "Heb je die versterker gevonden?") == (
        "Ja, ik zie Alba AVR-21 in Home Assistant via receiver.")
    matches.assert_called_once_with(["alba", "receiver"], ["media_player"])
    assert say(5, "household_member", "Start de proef.", "member-b") == "Aparte beurt."
    history = case.journal.recent.return_value
    assert say(6, "owner", "Ja.") == "Welke informatie bedoel je?"
    assert other_turns[0] == ("guest", None, "Een gastenradio.")
    assert all(after_unbound_turn(row[2]) for row in other_turns[1:])
    assert [after_unbound_turn(turn.text) for turn in owner_turns] == [False, True, True]
    assert previous_exchange(owner_turns[-1], history) is None
    assert "Alba AVR-21" in prompts["turn:2"] and "alleen instemming" in prompts["turn:2"]
    assert all(fragment not in prompts["turn:2"] for fragment in ("gastenradio", "andere versterker", "Start de proef"))
    assert case.journal.commit_reply.call_count == 3
