"""A current question keeps its own observations, even after a source failure."""
import hashlib
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter
from eva.adapters.connectors.home_assistant_api import HomeAssistantApiTool
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.providers.home_assistant import HomeAssistantProviderFactory, HomeAssistantProviderSettings
from eva.application.conversation import ConversationActionCall, LivingConversation
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.application.test_delegated_read_alternatives import API, ENTITY, GET, INVENTORY
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_scheduled_tool_nullability import configured


def test_foreground_recovers_with_fresh_evidence_per_question(database, monkeypatch):
    service, original, clock = configured(database, "fresh-foreground")
    journal = PostgresConversationJournal(database, service.conversation_scope)
    calls = []

    def unavailable(self, arguments):
        assert arguments == GET
        calls.append(API)
        return {"success": False, "request_sent": True, "http_status": 503}

    async def inventory(self):
        calls.append(INVENTORY)
        rows = [{"entity_id": ENTITY + "_other", "domain": "light", "name": ENTITY, "state": "on"}]
        if state is not None:
            rows.append({"entity_id": ENTITY, "domain": "light", "state": state})
        return {"captured_at": clock[0].isoformat(), "areas": [], "coverage": {}, "entities": rows}

    monkeypatch.setattr(HomeAssistantApiTool, "_request", unavailable)
    monkeypatch.setattr(HomeAssistantAdminAdapter, "household_inventory", inventory)
    settings = HomeAssistantProviderSettings("http://127.0.0.1:1", "fixture", False, (),
        (hashlib.sha256(original.principal_id.encode()).hexdigest(),), ("light",), api_enabled=True)
    tools = HomeAssistantProviderFactory.build(settings, database).external_tools
    work = PostgresDelegatedWorkActions(database, service)
    actions = PostgresConversationActions(database, external_tools=(*tools, work))

    def choose(current, context):
        assert current == turn
        last = context["completed_action"]
        if last is None:
            return ConversationActionCall("check", API, GET.copy())
        first, = context["prior_actions"]
        assert first.call.name == API and first.output["result"]["http_status"] == 503
        assert last.call.name == INVENTORY and last.call.arguments["snapshot_sha256"] == ""
        assert last.call.arguments["query"] == "entity_id=" + ENTITY
        rows = last.output["inventory"]["items"]
        assert rows == ([] if state is None else [{"entity_id": ENTITY, "state": state}])
        if not rows:
            return "Ik kan de lamp nu niet vinden."
        return "De lamp staat aan." if rows[0]["state"] == "on" else "De lamp staat uit."

    model = Model(choose)
    runtime = PostgresHindsightMemoryRuntime(database, Mock(),
        LivingConversation(_Memory(), model, IDENTITY, actions), Mock(), actions, background_work_enabled=False)
    for index, (state, expected) in enumerate((
        ("on", "De lamp staat aan."), ("off", "De lamp staat uit."), (None, "Ik kan de lamp nu niet vinden."),
    ), 1):
        clock[0] += timedelta(seconds=5)
        turn = replace(original, message_id=f"check:{index}", text="Staat de bureaulamp aan?",
            occurred_at=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
        reply = runtime._respond_admitted(turn)
        assert reply.text == expected
        assert journal.committed_reply(turn) == runtime._respond_admitted(turn) == reply
        assert calls == [API, INVENTORY] * index and len(model.calls) == 2 * index
        assert service.store.list_owned(**service._owner) == ()
