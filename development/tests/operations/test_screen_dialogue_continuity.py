"""Private screen turns through the admitted core, with a local provider transport."""
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from eva.application.conversation import GroundedReply
from eva.application.outcome_learning import previous_exchange
from eva.bootstrap import room_facts
from tests.bootstrap import test_native_dialogue as dialogue
from tests.model.test_pydantic_conversation_model import _identity, _memory, _phase_transport_adapter
from tests.model.test_screen_subject import pair, spoken

case = dialogue.case


def offline_dialogue(case, tmp_path, monkeypatch, answers):
    """Keep the real prompt builder. Only committed replies become local history."""
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    prompts = {}

    def respond(turn, recent, *, before_step, model_journal):
        assert model_journal is case.journal
        answer = answers[turn.message_id]
        model, _, requests, _ = _phase_transport_adapter(
            tmp_path, monkeypatch, [("final_answer", (answer,))])
        result = model.generate(turn, _identity(), _memory(), recent, available_actions=())
        request, = requests
        prompts[turn.message_id] = json.dumps(request, ensure_ascii=False)
        assert result.text == answer
        return GroundedReply(turn.conversation_id, turn.message_id, answer, (),
                             turn.occurred_at, result.provider, result.usage)

    def commit(turn, reply):
        assert (reply.conversation_id, reply.message_id) == (turn.conversation_id, turn.message_id)
        case.journal.recent.return_value += pair(turn, case.journal.commit_reply.call_count, reply.text)
        return reply

    case.model.side_effect = respond
    case.journal.commit_reply.side_effect = commit
    return prompts


def test_five_screen_turns_use_the_current_device_then_continue_with_verified_history(case, tmp_path, monkeypatch):
    intro = spoken(0, "Een Alba versterker.")
    intro = replace(intro, text="[Apparaat voor dit gesprek. Proefscherm.] " + intro.text)
    check = spoken(1, "Heb je die versterker ook daadwerkelijk gevonden?", marked=False)
    change = spoken(2, "Zie jij de luidspreker in de keuken?")
    follow = spoken(3, "Kun je daar de muziek afspelen?")
    correct = spoken(4, "Nee, ik bedoelde alleen de begintijd.", marked=False)
    prompts = offline_dialogue(case, tmp_path, monkeypatch, {
        intro.message_id: "Ik heb nog niet gecontroleerd welke dat is.",
        follow.message_id: "Wil je de proefmelodie horen?",
        correct.message_id: "De begintijd is nog onbekend.",
    })
    matches = Mock(side_effect=[
        [{"model": "Alba AVR-21", "platform": "receiver"}],
        [{"model": "Ficta S2", "platform": "stream"}],
    ])
    station = SimpleNamespace(_device_context=SimpleNamespace(device_matches=matches),
                              _principal_in_allowlist=lambda _: True, available_for=Mock(return_value=True))
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)

    case.run(intro)
    first, second = case.run(check), case.run(change)
    assert matches.call_args_list == [call(["alba", "receiver"], ["media_player"]),
                                      call(["speaker", "keuken"], ["media_player"])]
    assert station.available_for.call_args_list == [call(check), call(check), call(change), call(change)]
    assert "Alba AVR-21" in first.text and "Ficta S2" in second.text and "Alba" not in second.text
    for result in (first, second):
        assert result.provider == "core:device-registry" and result.model_usage.model_attempts == 0

    assert previous_exchange(follow, case.journal.recent.return_value) is None
    proposal = case.run(follow)
    case.run(correct)
    assert list(prompts) == [intro.message_id, follow.message_id, correct.message_id]
    assert "Zie jij de luidspreker in de keuken?" in prompts[follow.message_id]
    assert second.text in prompts[follow.message_id]
    assert "Kun je daar de muziek afspelen?" in prompts[correct.message_id]
    assert proposal.text in prompts[correct.message_id]
    for index, turn in ((3, follow), (4, correct)):
        prompt = prompts[turn.message_id]
        assert f"Beurt {index} bevat een vraag van deze persoon" in prompt
        assert "Neem geen opdracht of toestemming over" in prompt and "% stemmatch" not in prompt
    assert case.journal.commit_reply.call_count == case.journal.recent.call_count == 5
    assert matches.call_count == 2


@pytest.mark.parametrize("confirmation", ("Ja.", "Ja, graag!", "Oké", "DOE MAAR", "Akkoord."))
def test_unbound_assent_cannot_confirm_a_previous_proposal(case, tmp_path, monkeypatch, confirmation):
    offer = spoken(0, "Kan ik een proefsignaal laten horen?", marked=False)
    assent = spoken(1, confirmation)
    prompts = offline_dialogue(case, tmp_path, monkeypatch, {
        offer.message_id: "Zal ik het signaal starten?",
    })
    station = Mock(side_effect=AssertionError("unexpected device read"))
    monkeypatch.setattr(room_facts, "_station", station)
    case.run(offer)
    assert previous_exchange(assent, case.journal.recent.return_value) is None
    answer = case.run(assent)
    assert answer.provider == "core:turn-clarification" and answer.model_usage.model_attempts == 0
    assert answer.text == "Wat wil je dat ik doe?"
    assert list(prompts) == [offer.message_id]
    station.assert_not_called()
