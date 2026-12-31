"""Private first-phase selection never grants, dispatches or irreversibly hides an action."""
from types import SimpleNamespace as NS

import pytest

from eva.adapters.model.tool_namespaces import direct_candidates, phase_catalog
from eva.application.skill_guidance import SkillInputHint
from eva.application.tool_vocabulary import RecentToolHint
from eva.application.voice_context import VoiceContext, voice_context

DISCOVER = "discover_tools"
BUILD = "build_and_run_capability"
READER = "read_personal_source"
SCREEN = "beheer_wandscherm"
GOAL = "create_bounded_durable_goal"
CONTROLS = ("stop_related_work", "cancel_active_durable_goal", "revoke_website_permission",
            "search_public_info", "speak_and_continue", "custom_extension")
HIDDEN = ("gateway_meter",)
NAMES = (DISCOVER, BUILD, READER, SCREEN, GOAL, *CONTROLS, *HIDDEN)
CATALOG = {name: NS(description="", input_schema={}) for name in NAMES}
QUESTION = "Waar ligt IJsland?"


def select(text=QUESTION, *, history=(), names=NAMES, receipts=(), deferred=HIDDEN,
           reply=None, project=None, media=None):
    turn = NS(text=text, reply_context=reply, project_id=project, media_context=media)
    preferred = direct_candidates(text, CATALOG, names, None, conversation_id="dashboard:fixture",
                                   history=history, deferred=deferred)
    return phase_catalog(names, frozenset(deferred), receipts, preferred, False, (), turn)


def test_wall_presentation_does_not_choose_tools_for_the_speaker():
    from dataclasses import replace

    from eva.adapters.model.tool_namespaces import catalog_question
    from eva.application.direct_contact import UNBOUND_TURN, WALL_GUIDANCE
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL
    from tests.model.test_pydantic_conversation_model import _turn

    for boundary in ("", UNBOUND_TURN):
        spoken = DEVICE + LABEL + boundary + QUESTION
        raw = screen_prompt(spoken, QUESTION)
        turn = replace(_turn(), text=raw, conversation_id="dashboard:fixture")
        view = catalog_question(turn, (), None, ())
        assert view.text == QUESTION
        assert turn.text == raw and WALL_GUIDANCE in raw
        assert select(view.text)[0] == select(QUESTION)[0]


def test_history_reuses_only_an_identical_screen_frame():
    from eva.adapters.model.private_contact import screen_history
    from eva.application.direct_contact import UNBOUND_TURN, WALL_GUIDANCE
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL, USER
    from dataclasses import replace

    fresh = screen_prompt(DEVICE + LABEL + QUESTION, QUESTION)
    previous = replace(USER, text=DEVICE + LABEL + UNBOUND_TURN + WALL_GUIDANCE + "Wat zei ik?")
    different = replace(previous, text=previous.text.replace("webdashboard", "tabletscherm"))
    unbound = replace(previous, source_turn_sha256=None)
    rows = (previous, different, unbound)
    shown = screen_history(rows, fresh)
    assert shown[0].text == LABEL + UNBOUND_TURN + "Wat zei ik?"
    assert shown[1:] == rows[1:]
    assert WALL_GUIDANCE in rows[0].text
    assert screen_history(rows, QUESTION) == rows


def test_discovery_reopens_authorized_actions_even_after_an_empty_result():
    offered, guide, _ = select()
    assert offered == (DISCOVER, *CONTROLS)
    assert all(name in guide for name in (BUILD, READER, SCREEN, GOAL))
    search = NS(call=NS(name=DISCOVER), output={"result": {"tools": []}})
    assert select(receipts=(search,)) == (NAMES, "", ())
    # The host can revoke access between phases.
    reduced = tuple(name for name in NAMES if name != READER)
    assert select(names=reduced, receipts=(search,))[0] == reduced


@pytest.mark.parametrize("text,history,expected", [
    ("Wat staat er in mijn agenda?", (), READER),
    ("Welke berekeningen heb je al geleerd?", (), BUILD),
    ("Hoeveel dozen zijn nodig voor 41 stuks?", (), BUILD),
    (QUESTION, (SkillInputHint("match"),), BUILD),
    (QUESTION, (RecentToolHint("recent", READER),), READER),
    ("Wat doet beheer_wandscherm?", (), SCREEN),
])
def test_direct_matches_are_not_deferred(text, history, expected):
    assert expected in select(text, history=history)[0]


def test_untrusted_text_never_pins_the_builder():
    assert BUILD not in select(history=("match",))[0]


def test_followup_or_missing_discovery_preserves_original_paths():
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert select()[0] == NAMES[:-1]
    for kwargs in ({"reply": "reply"}, {"project": "project"}, {"media": "image"}):
        assert select(**kwargs)[0] == NAMES[:-1]
    assert select(names=NAMES[1:])[0] == NAMES[1:]
    assert select(deferred=())[0] == NAMES
    assert select(receipts=(NS(call=NS(name="search_personal_memory")),))[0] == NAMES[:-1]
