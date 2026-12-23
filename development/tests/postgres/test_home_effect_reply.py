"""Lost effect replies require new evidence, not another write."""
from dataclasses import replace

import pytest

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import external_timeline_scope
from eva.application.conversation import ConversationActionCall, LivingConversation
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.application.test_fast_smart_home_and_stage_show import _private_turn
from tests.application.test_home_effect_recovery import home as home, _row
from tests.postgres.test_operational_timeline import timeline_engine as timeline_engine


@pytest.mark.parametrize("confirmation", ["correct", "other", "unreachable"])
def test_correct_only_before_dispatch_and_reconcile_a_lost_reply(timeline_engine, home, monkeypatch, confirmation):
    turn = replace(_private_turn("Schakel de bureaulamp in.", conv_id="effect:" + confirmation),
                   conversation_id="telegram:101")
    journal = PostgresConversationJournal(timeline_engine,
        external_timeline_scope(turn.tenant_id, turn.installation_id, "missing scope"))
    journal.admit(turn)
    requests = []
    states = {"light.study": "off", "light.other": "on"}

    def request(method, path, body=None):
        requests.append((method, path))
        if method == "POST":
            assert path == "/api/services/light/turn_on"
            assert body is not None and body["entity_id"] in ("light.study", ["light.study"])
            states["light.study"] = "on"
            raise TimeoutError("write accepted, response lost")
        if path == "/api/states/light.study":
            raise TimeoutError("direct read unavailable")
        assert path == "/api/states"
        if len(requests) > 1 and confirmation == "unreachable":
            raise TimeoutError("inventory unavailable")
        return [_row(key, value) for key, value in states.items()
                if len(requests) == 1 or confirmation == "correct" or key != "light.study"]

    monkeypatch.setattr(home, "_ha_request", request)
    actions = PostgresConversationActions(timeline_engine, external_tools=(home,))
    name = SMART_HOME_LIVE.name
    receipts = []

    def choose(source, context):
        assert source == turn
        last = context["completed_action"]
        if last is None:
            return ConversationActionCall("invalid", name, {"operation": "switch", "target": "light.study"})
        receipts.append(last)
        if last.output["status"] == "invalid_input":
            assert last.output["action_admitted"] is False and not requests
            assert name in context["available_actions"]
            return ConversationActionCall("fixed", name, {
                "operation": "control_lights", "target": "light.study", "state": "on"})
        if confirmation != "correct":
            assert name not in context["available_actions"]
        return "De bureaulamp staat aan."

    conversation = LivingConversation(_Memory(), Model(choose), IDENTITY, actions)
    reply = conversation.respond(turn, model_journal=journal)
    journal.commit_reply(turn, reply)
    assert journal.committed_reply(turn) == reply
    assert requests == [("GET", "/api/states"), ("POST", "/api/services/light/turn_on"),
                        ("GET", "/api/states/light.study"), ("GET", "/api/states")]
    assert states["light.study"] == "on"
    rejected, final = receipts
    assert rejected.output["status"] == "invalid_input"
    if confirmation == "correct":
        assert final.output["status"] == "verified"
        assert reply.text == "De bureaulamp staat aan."
    else:
        assert final.output["status"] == "effect_unconfirmed"
        assert final.output["external_state_verified"] is False
        assert "niet bevestigd" in reply.text and "staat aan" not in reply.text
