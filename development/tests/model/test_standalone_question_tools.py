"""A private information question still has all active controls and a path to learning."""
from types import SimpleNamespace as NS
from typing import Any

import pytest

from eva.adapters.model.tool_namespaces import direct_candidates, phase_catalog
from eva.application.skill_guidance import SkillInputHint
from eva.application.tool_vocabulary import RecentToolHint
from eva.providers.human_understanding_actions import HumanUnderstandingActions

LEARNING, = HumanUnderstandingActions.conversation_tools()
FIND, BUILD, VAULT = "discover_tools", "build_and_run_capability", "use_vault_service"
AUTOMATION = "beheer_dagelijkse_automatiseringen"
CONTROLS = ("stop_related_work", "stop_delegated_work", "revoke_website_permission",
            "cancel_work_chain", "cancel_scheduled_work", "stop_own_initiative",
            "cancel_active_durable_goal", "stop_document_project", "stop_prepared_document_project")
BASE = (FIND, *CONTROLS, "search_public_info", "custom_extension")
HIDDEN = ("gateway_meter",)
NAMES = (*BASE, BUILD, VAULT, AUTOMATION, LEARNING.name, *HIDDEN)
TOOLS: dict[str, Any] = {name: NS(description="", input_schema={}) for name in NAMES}
TOOLS[LEARNING.name] = LEARNING


def select(text, *, history=(), names=NAMES, receipts=(), **context):
    preferred = direct_candidates(text, TOOLS, names, None, conversation_id="dashboard:fixture",
                                   history=history, deferred=HIDDEN)
    turn = NS(text=text, **{"reply_context": None, "media_context": None, "project_id": None, **context})
    return phase_catalog(names, frozenset(HIDDEN), receipts, preferred, False, (), turn)


@pytest.mark.parametrize("text", [
    "Waar ligt de Donau?", "Waarom drijft hout?", "How does ice form?",
    "Wat is de hoofdstad van Finland? Geef alleen de plaatsnaam.",
    "Welke kleur heeft een smaragd? Noem alleen de kleur.",
])
def test_standalone_information_defers_only_unmatched_tools(text):
    offered, guide, _ = select(text)
    assert offered == BASE and FIND in guide
    # An independent question can omit the second list of names. Discovery
    # still opens the entire authorized catalog, including learning.
    receipt = NS(call=NS(name=FIND), output={"result": {"tools": []}})
    assert select(text, receipts=(receipt,)) == (NAMES, "", ())
    assert BUILD in select(text, history=(SkillInputHint("match"),))[0]
    for name in (LEARNING.name, VAULT):
        hint = RecentToolHint("history", name)
        assert name in select(text, history=(hint,))[0]
        reduced = tuple(n for n in NAMES if n != name)
        offered, guide, _ = select(text, history=(hint,), names=reduced)
        assert name not in offered and name not in guide


@pytest.mark.parametrize("text", [
    "Hoe kun je mijn antwoorden voortaan korter maken?",
    "Wat is het verschil? Onthoud dat korte voorbeelden helpen.",
    "Waarom zo formeel en voortaan graag korter?",
    "What can I change?", "Wat doet record_human_understanding?",
])
def test_feedback_and_explicit_references_retain_learning(text):
    assert LEARNING.name in select(text)[0]


def test_discovery_restores_current_grants_even_after_no_hits():
    question = "Wanneer begint de winter?"
    receipt = NS(call=NS(name=FIND), output={"result": {"tools": []}})
    assert select(question, receipts=(receipt,)) == (NAMES, "", ())
    assert LEARNING.name in select(question, reply_context="previous")[0]
    assert LEARNING.name in select(question, names=NAMES[1:])[0]
    assert VAULT in select("Wat is de temperatuur?")[0]


@pytest.mark.parametrize("text,expected", [
    ("Zet alleen de lampen op zolder aan", VAULT),
    ("Wat is alleen de temperatuur?", VAULT),
    ("Welke sensoren meten alleen de wind?", VAULT),
    ("Welke terugkerende briefings zijn er? Geef alleen de titels.", AUTOMATION),
])
def test_output_restriction_preserves_specific_household_matches_and_grants(text, expected):
    def rank(available):
        return direct_candidates(text, TOOLS, available, None,
                                 conversation_id="dashboard:fixture", deferred=HIDDEN)

    assert rank(NAMES) & {VAULT, AUTOMATION} == {expected}
    assert expected in select(text)[0]
    reduced = tuple(name for name in NAMES if name != expected)
    assert not rank(reduced) & {VAULT, AUTOMATION}
    offered, guide, _ = select(text, names=reduced)
    assert expected not in offered and expected not in guide
