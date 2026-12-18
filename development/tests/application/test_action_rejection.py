"""Rejected follow-ups cannot invent a successful action or an unrelated research job."""

import asyncio
from unittest.mock import Mock

import pytest

from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter, HomeAssistantHouseholdTool
from eva.application.action_rejection import human_rejection
from eva.application.background_execution import BackgroundExecutionScope, background_execution
from eva.application.conversation import (
    ConversationActionCall as Call,
    ConversationActionInputRejected,
    ConversationActionReceipt as Receipt,
    LivingConversation,
    publish_conversation_text,
    stream_conversation_text,
)
from tests.application.test_contact_model import Actions, IDENTITY, Model, turn
from tests.application.test_conversation import _Memory

_HOME = "control_or_read_smart_home"
_READ = "read_home_assistant_inventory"


class _Home(Actions):
    def memory_query_hints(self, turn):
        return ()


@pytest.mark.parametrize("repeat", [False, True])
def test_unresolved_lamp_then_rejected_lookup_reports_the_real_obstacle(repeat):
    class Home(_Home):
        action_names = (_HOME, _READ)

        def execute(self, turn, call):
            assert call.name == _HOME
            return Receipt(call, {"status": "target_not_found"})

        def can_continue_after(self, t, receipt):
            return True

        def execute_step(self, t, call, *, step_index):
            assert step_index == 1 and call.name == _READ
            tool = HomeAssistantHouseholdTool(Mock(spec=HomeAssistantAdminAdapter))
            asyncio.run(tool.prepare(t, call))
            pytest.fail("invalid inventory arguments were admitted")

    def choose(t, context):
        last = context["completed_action"]
        if last is None:
            return Call("switch", _HOME, {"operation": "control_lights", "target": "light.private", "state": "off"})
        if last.call.name == _HOME:
            return Call("lookup", _READ, {})
        assert last.output["action_admitted"] is False
        assert "no work has started" not in last.output["instruction"]
        if repeat:
            return Call("retry", _READ, {})
        publish_conversation_text("Het licht is uit.", tools_disabled=False, final_answer=True)
        return "Het licht is uit."

    emitted = []
    with stream_conversation_text(emitted.append):
        reply = LivingConversation(_Memory(), Model(choose), IDENTITY, Home()).respond(turn("lamp"))
    assert not emitted
    assert reply.text == "Ik vind die lamp niet. Welke lamp of kamer bedoel je precies?"


def test_rejected_lamp_input_keeps_unrelated_research_out_of_model_and_user_text():
    class Home(_Home):
        action_names = (_HOME,)

        def execute(self, turn, call):
            raise ConversationActionInputRejected(("brightness_pct",))

    def choose(t, context):
        last = context["completed_action"]
        if last is None:
            return Call("brightness", _HOME, {"operation": "control_lights", "brightness_pct": 101})
        assert "onderzoek" not in last.output["reason"]
        return "Gelukt."

    reply = LivingConversation(_Memory(), Model(choose), IDENTITY, Home()).respond(turn("brightness"))
    assert reply.text == "Hoe helder wil je het licht hebben, van 1 tot 100 procent?"


@pytest.mark.parametrize("status", ["verified", "partial", "effect_unconfirmed"])
def test_failed_followup_does_not_deny_earlier_effects(status):
    prior = Receipt(Call("first", _HOME, {"operation": "control_lights"}), {"status": status})
    text = human_rejection(Call("second", _READ, {}), ("unknown",), "intern", [prior])
    assert "niet gestart" not in text and "onderzoek" not in text and "intern" not in text
    if status == "effect_unconfirmed":
        assert "nog niet bevestigd" in text


def test_public_research_keeps_a_specific_safe_explanation():
    text = human_rejection(Call("search", "start_background_research", {}), ("question",),
                           "privécontext in secret_value", [])
    assert "onderzoek is nog niet gestart" in text and "privégegevens" in text
    assert "secret_value" not in text


def test_rejected_background_step_cannot_be_mistaken_for_worker_completion():
    from eva.bootstrap.delegated_digital_runner import _INTERNAL_TOOL_REJECTION_MARKER

    call = Call("unknown", "inspect_item", {})
    with background_execution(BackgroundExecutionScope(turn(), "work:test")):
        assert human_rejection(call, (), "intern", []) == _INTERNAL_TOOL_REJECTION_MARKER
    assert _INTERNAL_TOOL_REJECTION_MARKER not in human_rejection(call, (), "intern", [])


def test_rejected_second_lookup_does_not_deny_the_first_one():
    lookup = Call("lookup", "search_public_info", {})
    prior = Receipt(lookup, {"status": "verified"})
    next_step = Call("research", "start_background_research", {})
    text = human_rejection(next_step, ("options",), "intern", [prior])
    assert "vervolgvraag" in text and "bronnen" in text
    assert "onderzoek is nog niet gestart" not in text


@pytest.mark.parametrize(("tool", "field", "topic"), [
    ("send_camera_photo", "source_mode", "livebeeld"),
    ("read_recent_activity", "local_date", "datum"),
    ("home_assistant_request", "target_query", "apparaat"),
    ("inspect_item", "unknown", "Deze stap"),
])
def test_other_actions_never_echo_diagnostics_or_invent_research(tool, field, topic):
    text = human_rejection(Call("call", tool, {}), (field,), "private_instructions", [])
    assert topic in text and "private_instructions" not in text and "onderzoek" not in text


def test_followup_preserves_distinct_work_and_delivery_evidence_without_replaying_text():
    from eva.bootstrap.delegated_digital_runner import _INTERNAL_TOOL_REJECTION_MARKER

    def read(key, delivered, returned=None, state="succeeded"):
        return Receipt(Call("fetch", "get_delegated_work", {"work_id":key}), {
            "status":"verified", "operation_result":{"operation":"get", "work":{
                "work_id":returned or key, "state":state, "result_available":True,
                "result":{"output":"private text claiming an effect", "verified":False},
                "delivery":{"state":"delivery_acknowledged" if delivered else "pending"},
            }},
        })
    call = Call("check", _HOME, {"operation":"read_calendars"})
    def explain(*items):
        return human_rejection(call, ("calendar_date",), "intern", list(items))
    a, b = read("a", True), read("b", True)
    text = explain(a, a, b)
    assert "2 eerdere opdrachten" in text and "bezorging" in text and "periode" in text
    assert "private" not in text and "intern" not in text and "opgeslagen in de agenda" not in text
    assert "bezorging" not in explain(a, read("b", False))
    assert "resultaat" not in explain(read("a", True, returned="b"))
    assert "resultaat" not in explain(a, read("a", True, state="failed"))
    assert "resultaat" not in explain(a, Receipt(a.call, {"status": "unavailable"}))
    assert "bezorging" in explain(a, Receipt(Call("step", _READ, {}), {"status": "verified"}))
    assert "resultaat" not in explain(Receipt(Call("search", "search_delegated_work", {}), a.output))
    with background_execution(BackgroundExecutionScope(turn(), "work:test")):
        assert explain(a, b) == _INTERNAL_TOOL_REJECTION_MARKER
