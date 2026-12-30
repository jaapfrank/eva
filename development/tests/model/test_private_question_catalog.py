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
