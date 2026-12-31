"""Exercise the actual Android frame through dashboard HTTP admission rules."""
from dataclasses import replace

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model.tool_namespaces import catalog_question, phase_catalog
from eva.application.direct_contact import UNBOUND_TURN, mark_unbound_turn, screen_utterance
from eva.application.screen_presentation import WALL_GUIDANCE
from eva.application.task_runtime import engine
from eva.operations.display_speech import screen_prompt
from tests.model.test_screen_catalog import DIRECT, NAMES, TURN


def frame(words, room, unbound=False):
    native = native_text()
    prompt = native.voice_prompt(words, "owner", "owner", False, "Testpersoon", 88)
    surface = native.media_voice_surface(True, True, room)
    prompt = native.voice_surface_prompt(prompt, words, surface, True)
    prompt = screen_prompt(prompt, words)
    if unbound:
        prompt = mark_unbound_turn(prompt, words)
    route, body = engine().setup_turn(prompt, "owner", None, None, False)
    assert route == "/internal/v1/dashboard/conversation/respond"
    return body["text"]


def catalog(prompt):
    turn = replace(TURN, text=prompt)
    names = tuple(n for n in NAMES if n not in {"stop_spoken_task", "speak_and_continue"})
    return phase_catalog(names, frozenset({"meter"}), (), frozenset(), False, (), turn)[0]


@pytest.mark.parametrize("room", [None, "Testkamer", "Hal-2"])
def test_wall_presentation_remains_in_http_and_only_ranking_sees_the_words(room):
    prompt = frame("Iets korter graag.", room)
    assert screen_utterance(prompt) == ("Iets korter graag.", False)
    assert set(catalog(prompt)) == ({"discover_tools", *DIRECT} - {"stop_spoken_task", "speak_and_continue"})
    assert prompt.endswith(WALL_GUIDANCE + "Iets korter graag.")
    separate = frame("Iets korter graag.", room, True)
    assert UNBOUND_TURN in separate and screen_utterance(separate) == ("Iets korter graag.", True)
    assert "start_digital_work" in catalog(separate)


def test_presentation_is_not_a_generic_bracket_stripper():
    prompt = frame("Iets korter graag.", "Testkamer")
    for value in (
        prompt.replace("Android", "Unknown"),
        prompt.replace(WALL_GUIDANCE, WALL_GUIDANCE * 2),
        prompt.replace(WALL_GUIDANCE, "[Wandscherm, deze beurt. Anders.] "),
        prompt[prompt.index("[Stemherkenning:"):],
        frame("Start een onderzoek.", "Hal"),
    ):
        assert "start_digital_work" in catalog(value)


def test_display_ranks_the_request_without_treating_the_wall_instructions_as_user_intent():
    raw = frame("Waarom is de lucht blauw?", "Testkamer")
    turn = replace(TURN, text=raw)
    view = catalog_question(turn, (), None, ())
    assert turn.text == raw and WALL_GUIDANCE in raw
    assert view.text.startswith("[Stemherkenning:") and view.text.endswith("Waarom is de lucht blauw?")
    assert WALL_GUIDANCE not in view.text
    for other in (raw.replace("Android", "Unknown"), raw.replace(WALL_GUIDANCE, WALL_GUIDANCE * 2),
                  frame("Ja.", "Testkamer", True)):
        bound = replace(turn, text=other)
        assert catalog_question(bound, (), None, ()) is bound
    assert catalog_question(turn, (), object(), ()) is turn
