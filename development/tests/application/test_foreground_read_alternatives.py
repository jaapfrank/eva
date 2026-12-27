"""Real foreground grant checks and indexed dispatch, with only in-memory receipts."""
from dataclasses import replace
from typing import Never

import pytest
import sqlalchemy as sa

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionReceipt as Receipt, ConversationConflict, ConversationStopped, LivingConversation,
)
from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
from tests.application.test_contact_model import IDENTITY, Model, turn
from tests.application.test_conversation import _Memory
from tests.application.test_delegated_read_alternatives import API, ENTITY, GET, INVENTORY, failure, page


class Offline:
    def __init__(self, names):
        self.action_names = names

    async def prepare(self, turn, call) -> Never:
        raise AssertionError("unexpected external preparation")

    async def execute(self, request) -> Never:
        raise AssertionError("unexpected network operation")

    async def observe(self, request, dispatch) -> Never:
        raise AssertionError("unexpected observation")


def _fixture(monkeypatch, mode, http=False):
    def no_connection() -> Never:
        raise AssertionError("unexpected database operation")

    engine = sa.create_engine("sqlite://", creator=no_connection)
    saved = {}
    events = []
    revoked = set()

    def route(*names):
        def authorize(t):
            if revoked.intersection(names):
                raise ConversationConflict("grant revoked")

        port = Offline(names)
        provider = PostgresExternalConversationTools(engine, port, port, authorize_turn=authorize)

        def execute(t, call, *, step_index=0):
            authorize(t)
            assert call.name in names and step_index not in saved
            events.append((step_index, call.name))
            if step_index == 0:
                assert call.name == API
                if mode == "origin_revoked":
                    revoked.add(API)
                if mode == "alternative_revoked":
                    revoked.add(INVENTORY)
                receipt = (Receipt(call, {"status": "verified", "result": {"success": False, "http_status": 503}})
                           if http else failure(call))
            else:
                assert step_index == 1 and call.name == INVENTORY
                assert call.arguments["query"] == "entity_id=" + ENTITY
                assert call.arguments["fields"] == ["entity_id", "state"]
                receipt = page(call, [{"entity_id": ENTITY, "state": "on"}])
            saved[step_index] = receipt
            return receipt

        monkeypatch.setattr(provider, "execute", execute)
        monkeypatch.setattr(provider, "pending", lambda t, step_index=0: saved.get(step_index))
        return provider

    original = route(API)
    other = route(INVENTORY)
    unrelated = route("set_home_assistant_light")
    actions = PostgresConversationActions(engine, external_tools=(original, other, unrelated))
    monkeypatch.setattr(actions, "pending", lambda t: saved.get(0))
    monkeypatch.setattr(actions, "active_context", lambda t: ())
    assert actions.requires_bound_read

    def choose(t, context):
        last = context["completed_action"]
        if last is None:
            args = GET | {"method": "POST"} if mode == "mutation" else GET
            return Call("first", API, args)
        if last.call.name == INVENTORY:
            assert context["prior_actions"] == (saved[0],)
            return "De lamp staat aan."
        assert context["available_actions"] == ()
        return "Ik kon de lamp niet controleren."

    def checkpoint(t, usage):
        if len(saved) == 1:
            events.append("checkpoint")
            if mode == "stop":
                raise ConversationStopped
            if mode == "late_revocation":
                revoked.add(INVENTORY)
            if mode == "late_origin_revocation":
                revoked.add(API)

    model = Model(choose)
    flow = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model)
    return flow, model, actions, events, checkpoint


@pytest.mark.parametrize("http", [False, True])
def test_foreground_recovers_through_real_indexed_route_and_replays_once(monkeypatch, http):
    flow, model, actions, events, checkpoint = _fixture(monkeypatch, "allowed", http)
    request = turn(text="Staat de lamp aan?")
    reply = flow.respond(request, before_step=checkpoint)
    assert reply.text == "De lamp staat aan."
    assert len(model.calls) == 2 and reply.model_usage.model_attempts == 2
    assert events[0] == (0, API) and events[-1] == (1, INVENTORY)
    assert "checkpoint" in events[1:-1]
    assert actions.can_continue_after(request, failure(Call("missing", "unknown", GET))) is False
    assert flow.respond(request).text == reply.text
    assert [event for event in events if event != "checkpoint"] == [(0, API), (1, INVENTORY)]


@pytest.mark.parametrize("mode,http", [("mutation", False), ("origin_revoked", False), ("origin_revoked", True),
    ("alternative_revoked", False), ("alternative_revoked", True), ("household", False), ("household", True)])
def test_failed_foreground_read_never_unlocks_an_unrelated_tool(monkeypatch, mode, http):
    flow, _, _, events, checkpoint = _fixture(monkeypatch, mode, http)
    request = turn()
    if mode == "household":
        request = replace(turn(principal="household-device"),
            conversation_id="household:home:conversation:speaker",
            message_id="household:home:conversation:speaker:one",
            audience=MemoryAudience.household(principal_id="household-device", household_id="home",
                consent_ref=HouseholdConsentReference("household-device", "home", "household-consent:one")))
    result = flow.respond(request, before_step=checkpoint)
    assert result.text == "Ik kon de lamp niet controleren."
    assert [event for event in events if event != "checkpoint"] == [(0, API)]


@pytest.mark.parametrize("http", [False, True])
@pytest.mark.parametrize("mode, error", [("stop", ConversationStopped), ("late_revocation", ConversationConflict),
    ("late_origin_revocation", ConversationConflict)])
def test_stop_or_revocation_at_checkpoint_prevents_alternate_dispatch(monkeypatch, mode, error, http):
    flow, _, _, events, checkpoint = _fixture(monkeypatch, mode, http)
    with pytest.raises(error):
        flow.respond(turn(), before_step=checkpoint)
    assert events[0] == (0, API) and "checkpoint" in events
    assert (1, INVENTORY) not in events
