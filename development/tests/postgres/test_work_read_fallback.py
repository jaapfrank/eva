"""One source turn, two authorized reads and a single durable outcome."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from eva.adapters.connectors.home_assistant_admin import (
    HomeAssistantAdminAdapter, HomeAssistantHouseholdTool, HomeAssistantInventorySnapshotUnavailable,
)
from eva.adapters.connectors.home_assistant_api import HomeAssistantApiTool
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
from eva.adapters.projection.hindsight import HindsightMemoryEngine
from eva.application.background_execution import BackgroundExecutionScope
from eva.application.conversation import ConversationActionCall, GroundedReply
from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
from eva.operations.delegated_work_worker import DelegatedWorkWorker
from eva.providers.mcp_autonomy import _SourceTurnLoader
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_delegated_read_alternatives import API, ENTITY, GET, INVENTORY
from tests.postgres.test_delegated_work_store import delegated_engine as delegated_engine
from tests.postgres.test_scheduled_tool_nullability import configured


@pytest.mark.parametrize("source", ["exact", "other", "unavailable"])
def test_worker_records_alternative_for_original_target_before_private_delivery(delegated_engine, monkeypatch, source):
    service, original, clock = configured(delegated_engine, "alternative-" + source)
    from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
    from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
    assert isinstance(service.digital_profile, DelegatedDigitalProfile)
    profile = replace(service.digital_profile, capability_ids=(API, INVENTORY))
    service.digital_profile = profile
    turn = replace(original, message_id="message:check", text="Controleer of de bureaulamp aan staat.")
    journal = PostgresConversationJournal(delegated_engine, service.conversation_scope)
    journal.admit(turn)
    contact = GroundedReply(turn.conversation_id, turn.message_id, "Ik controleer het.", (),
                            turn.occurred_at, "controlled")
    journal.commit_reply(turn, contact)
    work_id = service.execute("digital", turn, task=turn.text, request_key="one")["work"]["work_id"]
    calls = []

    def unavailable(arguments):
        assert arguments == GET
        calls.append(API)
        return {"success": False, "request_sent": True, "http_status": 503}

    async def inventory(**kwargs):
        calls.append(INVENTORY)
        assert kwargs["query"] == "entity_id=" + ENTITY and kwargs["fields"] == ["entity_id", "state"]
        if source == "unavailable":
            raise HomeAssistantInventorySnapshotUnavailable()
        rows = [{"entity_id": ENTITY + "_other", "name": ENTITY, "domain": "light", "state": "off"}]
        if source == "exact":
            rows.append({"entity_id": ENTITY, "domain": "light", "state": "on"})
        return HomeAssistantAdminAdapter._household_page(
            {"captured_at": "fixture", "areas": [], "coverage": {}, "entities": rows}, **kwargs)

    api = HomeAssistantApiTool(base_url="http://127.0.0.1:1", token="fixture")
    monkeypatch.setattr(api, "_request", unavailable)
    monkeypatch.setattr(api.admin, "household_page", inventory)

    class Inventory(HomeAssistantHouseholdTool):
        async def execute(self, request):
            return await super().execute(request)

        async def observe(self, request, dispatch):
            return await super().observe(request, dispatch)

    other = Inventory(api.admin)
    tools = tuple(PostgresExternalConversationTools(delegated_engine, tool, tool,
        authorize_turn=service.validate_authority) for tool in (api, other))
    answer = "De bureaulamp staat aan."

    def choose(current, context):
        assert current == turn
        if context["completed_action"] is None:
            return ConversationActionCall("first", API, GET.copy())
        return answer  # A premature success claim must fail without exact evidence.

    model = Model(choose)
    authority = SimpleNamespace(scope=service.store.scope, authorize_turn=service.validate_authority)
    runner = DelegatedDigitalRunner(service.store, profile,
        source_loader=_SourceTurnLoader(delegated_engine, authority),
        memory=SimpleNamespace(recall_for_presence=HindsightMemoryEngine._empty_presence),
        model=model, identity=IDENTITY, connector_tools=tools, clock=lambda: clock[0])
    worker = DelegatedWorkWorker(service.store, runner, worker_id="worker:alternative",
        release=profile.release, clock=lambda: clock[0])
    clock[0] += timedelta(seconds=1)
    disposition = asyncio.run(worker.run_once())
    assert calls == [API, INVENTORY], disposition
    assert asyncio.run(worker.run_once()) == "idle"
    assert len(model.calls) == 2 and journal.committed_reply(turn) == contact
    row = service.store.load(work_id, **service._owner)
    assert isinstance(row.spec, DelegatedDigitalWorkSpec)
    scope = BackgroundExecutionScope(turn, row.spec.execution_id)
    timeline = PostgresOperationalTimeline(delegated_engine, service.conversation_scope)
    receipts = []
    for index, tool in enumerate(tools):
        name = (API, INVENTORY)[index]
        operation = tool._historical_operation_id(turn, name, {"execution_namespace": scope.namespace}, index)
        events = timeline.events("tool:" + operation)
        admitted = events[0].payload["data"]
        assert isinstance(admitted, dict)
        assert admitted["source_message_id"] == turn.message_id and admitted["action_name"] == name
        assert admitted["execution_namespace"] == scope.namespace
        receipts.append(tool._receipt(turn, events, index, project=False))
    first, second = receipts
    assert first.output["result"]["http_status"] == 503
    assert second.call.call_id.startswith("eva_alt_") and second.call.arguments["query"] == "entity_id=" + ENTITY
    assert model.calls[-1][1]["completed_action"] == second
    assert row.usage is not None and row.usage.tool_calls == 2
    clock[0] += timedelta(seconds=4)
    if source == "exact":
        assert second.output["inventory"]["items"] == [{"entity_id": ENTITY, "state": "on"}]
        assert disposition == "succeeded" and row.result is not None and row.result.output == answer
        result = service.private_return(turn, "poll")["result"]
        assert result["work_id"] == work_id and result["output"] == answer
        identity = {key: result[key] for key in ("work_id", "operation_id")}
        assert service.private_return(turn, "authorize", **identity)["output_sha256"] == row.result.output_sha256
        assert service.private_return(turn, "ack", **identity)["status"] == "acknowledged"
        assert service.private_return(turn, "poll")["result"] is None
    else:
        assert disposition == "failed" and row.error_code == "incomplete_work"
        assert row.result is None
        if source == "other":
            assert second.output["inventory"]["items"] == []
        else:
            assert second.output["status"] == "failed"
