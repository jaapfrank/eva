"""Measure the actual SDK request with the transport replaced locally."""
from dataclasses import replace
from typing import Any
import json

import pytest

from eva.application.conversation import LivingConversation
from eva.application.direct_contact import plain_social_contact
from tests.application.test_contact_model import Actions, IDENTITY, turn
from tests.application.test_conversation import _Memory
from tests.model.test_pydantic_conversation_model import TOOL, _phase_transport_adapter


@pytest.mark.parametrize("text", ["Goedemorgen, Eva!", "Bedankt!", "Hoe gaat het met je?", "Tot straks"])
def test_plain_contact_is_a_whole_standalone_turn(text):
    assert plain_social_contact(turn(text=text))
    assert not plain_social_contact(replace(turn(text=text), project_id="bound"))


@pytest.mark.parametrize("text", ["Hoi, doe die lamp uit", "Ja", "Doe maar", "Stop", "Nog eens",
                                  "Dank je. En nu?", "Hoe gaat het met de verbouwing?", "Dagplanning"])
def test_even_short_requests_keep_their_tools(text):
    assert not plain_social_contact(turn(text=text))


@pytest.mark.parametrize("opening", ["Hallo, Eva!", "Welterusten!", "Ik ga slapen.",
                                     "Welterusten Eva, ik ga nu naar bed."])
def test_one_tool_free_request_keeps_character_and_next_command(tmp_path, monkeypatch, opening):
    adapter, _, requests, _ = _phase_transport_adapter(
        tmp_path, monkeypatch, [("final_answer", ("Hoi!",))])
    actions: Any = Actions()
    actions.action_names = (TOOL.name,)
    monkeypatch.setattr(actions, "active_context", lambda _: pytest.fail("unnecessary work context"))
    conversation = LivingConversation(_Memory(), adapter, IDENTITY, actions=actions, contact_model=adapter)
    conversation.respond(turn(text=opening))
    assert len(requests) == 1
    assert not requests[0].get("tools")
    assert "Huisgenoot." in json.dumps(requests[0])
    monkeypatch.setattr(actions, "active_context", lambda _: ())
    conversation.respond(turn(message="two", text="Hallo, Eva! Zet de woonkamer warmer."))
    assert len(requests) == 2 and TOOL.name in json.dumps(requests[1]["tools"])
    print("Serialized fixture bytes:", [len(json.dumps(row).encode()) for row in requests])


@pytest.mark.parametrize("text", [
    "Dankjewel! 😊", "Hé Eva, hoe is het ermee?", "Hey Eva! Alles goed?", "Hoe gaat ’t met je?",
    "Eindelijk gelukt!", "Ik heb gewonnen!", "Ik wil gewoon even m’n verhaal kwijt.",
    "Ik ben trots op je.", "Ik ben blij met jou, Eva!", "Ik ben echt teleurgesteld.", "Ik wil even kletsen.", "Eva, bedankt!",
])
def test_everyday_contact_needs_no_work_catalog(text):
    assert plain_social_contact(turn(text=text))


@pytest.mark.parametrize("text", [
    "Hé Eva, hoe is het met de bestelling?", "Eindelijk gelukt?", "Gelukt?", "Ik wil even ventileren",
    "Ik ben moe, doe het licht uit", "Ik heb gewonnen! Vertel dat aan Sam", "Wat vind jij ervan?",
    "Hé Eva, weet je nog hoe het ging?", "Ik wil even praten over mijn afspraken", "Ga verder.",
])
def test_combined_request_or_status_keeps_authorized_actions(text):
    assert not plain_social_contact(turn(text=text))
