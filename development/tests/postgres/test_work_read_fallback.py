"""One source turn, two authorized reads and a single durable outcome."""
import asyncio
import json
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
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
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


@pytest.mark.parametrize("source", ["exact", "other", "unavailable", "joined"])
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
    calls = []
    sibling = {}
    if source == "joined":
        from tests.postgres.test_scheduled_join import _view
        scheduler = ScheduledOwnerWork(service)
        first_id = scheduler.schedule(turn, request_key="first", request={
            "task": turn.text, "run_at": "now"})["schedule_id"]
        assert scheduler.run_once() == "dispatched"
        work_id = _view(service, first_id)["work_id"]
        sibling["schedule"] = scheduler.schedule(turn, request_key="second", request={
            "task": "Lees het tweede meetpunt.", "run_at": "now"})["schedule_id"]
        sibling["key"] = scheduler.schedule(turn, request_key="combine", request={
            "task": "Bundel beide metingen.", "after_schedule_id": [first_id, sibling["schedule"]],
        })["schedule_id"]
    else:
        work_id = service.execute("digital", turn, task=turn.text, request_key="one")["work"]["work_id"]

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
        if source == "joined":
            from tests.postgres.test_recurring_private_work import _start, _succeed
            # The independent claim must finish while the fallback is still outstanding.
            assert ScheduledOwnerWork(service).run_once() == "dispatched"
            sibling["id"] = _view(service, sibling["schedule"])["work_id"]
            second = _start(service, clock, sibling["id"])
            _succeed(service, second, clock, "Tweede meetpunt is uit.")
            sibling["pending"] = ScheduledOwnerWork(service).run_once()
            sibling["interim"] = service.private_return(turn, "poll")["result"]
        if source in ("exact", "joined"):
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
    if source == "joined":
        from tests.postgres.test_scheduled_join import _merged
        from tests.postgres.test_recurring_private_work import _start, _succeed

        assert disposition == "succeeded" and sibling["pending"] == "idle"
        assert sibling["interim"] is None
        assert ScheduledOwnerWork(service).run_once() == "dispatched"
        assert ScheduledOwnerWork(service).run_once() == "idle"
        key = sibling["key"]
        combined = json.loads(_merged(service, key).splitlines()[-1])
        assert [r["work_id"] for r in combined] == [work_id, sibling["id"]]
        assert [r["excerpt"] for r in combined] == [answer, "Tweede meetpunt is uit."]
        child_id = _view(service, key)["work_id"]
        child = _start(service, clock, child_id)
        _succeed(service, child, clock, "Bureaulamp aan, tweede meetpunt uit.")
        assert ScheduledOwnerWork(service).run_once() == "idle"
        assert asyncio.run(worker.run_once()) == "idle" and calls == [API, INVENTORY]
        assert len(service.store.list_owned(**service._owner, limit=10)) == 3
        clock[0] += timedelta(seconds=5)
        ready = service.private_return(turn, "poll")["result"]
        assert ready is not None and ready["work_id"] == child_id
        identity = {key: ready[key] for key in ("work_id", "operation_id")}
        assert ready["output"] == "Bureaulamp aan, tweede meetpunt uit."
        assert service.private_return(turn, "authorize", **identity)["output_sha256"] == ready["output_sha256"]
        assert service.private_return(turn, "ack", **identity)["status"] == "acknowledged"
        assert service.private_return(turn, "poll")["result"] is None
    elif source == "exact":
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


@pytest.mark.parametrize("mode", ["cancel", "stop", "existing", "future", "other-turn", "scalar"])
def test_summary_filter_releases_cancelled_inputs_and_preserves_independent_goals(delegated_engine, mode):
    from tests.postgres.test_recurring_private_work import _succeed
    from tests.postgres.test_scheduled_join import _calls, _view

    service, turn, clock = configured(delegated_engine, "input-" + mode)
    scheduler = ScheduledOwnerWork(service)
    keys, parents = [], []
    for i in range(2):
        key = scheduler.schedule(turn, request_key=f"part-{i}", request={
            "task": f"Lees meetpunt {i}", "run_at": "now"})["schedule_id"]
        keys.append(key)
        assert scheduler.run_once() == "dispatched"
        parents.append(_view(service, key)["work_id"])
    request = {"task": "Vergelijk", "after_schedule_id": keys}
    if mode == "existing":
        request = {"task": "Vergelijk", "after_work_id": parents}
    if mode == "future":
        request["run_at"] = (clock[0] + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if mode == "scalar":
        request["after_schedule_id"] = keys[0]
    plan_turn = turn
    if mode == "other-turn":
        plan_turn = replace(turn, message_id="message:other", text="Maak een vergelijking.")
        PostgresConversationJournal(delegated_engine, service.conversation_scope).admit(plan_turn)
    key = scheduler.schedule(plan_turn, request_key="combine", request=request)["schedule_id"]
    for i, call in enumerate(_calls(service, clock, parents)):
        _succeed(service, call, clock, f"Meting {i}")
    if mode in ("cancel", "stop"):
        assert service.private_return(turn, "poll")["result"] is None
        if mode == "cancel":
            assert scheduler.cancel(key)["status"] == "cancelled"
        else:
            assert scheduler.run_once() == "dispatched"
            child = _view(service, key)["work_id"]
            assert service.private_return(turn, "poll")["result"] is None
            service.execute("stop", turn, work_id=child, request_key="stop")
    received = set()
    for _ in parents:
        result = service.private_return(turn, "poll")["result"]
        received.add(result["work_id"])
        identity = {k: result[k] for k in ("work_id", "operation_id")}
        assert service.private_return(turn, "ack", **identity)["status"] == "acknowledged"
    assert received == set(parents)
    assert service.private_return(turn, "poll")["result"] is None


def test_mixed_schedule_never_delays_todays_result(delegated_engine):
    from tests.postgres.test_recurring_private_work import _start, _succeed
    from tests.postgres.test_scheduled_join import _view

    service, turn, clock = configured(delegated_engine, "mixed-deadlines")
    scheduler = ScheduledOwnerWork(service)
    tomorrow = (clock[0] + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    keys = [scheduler.schedule(turn, request_key=at, request={
        "task": "Controleer de meting.", "run_at": at})["schedule_id"] for at in ("now", tomorrow)]
    scheduler.schedule(turn, request_key="later", request={"task": "Vergelijk", "after_schedule_id": keys})
    assert scheduler.run_once() == "dispatched"
    work_id = _view(service, keys[0])["work_id"]
    _succeed(service, _start(service, clock, work_id), clock, "Vandaag aan.")
    assert scheduler.run_once() == "idle"
    result = service.private_return(turn, "poll")["result"]
    assert result["work_id"] == work_id and result["output"] == "Vandaag aan."


def test_existing_transfer_retries_after_join_registration(delegated_engine):
    from tests.postgres.test_recurring_private_work import _start, _succeed

    service, turn, clock = configured(delegated_engine, "retry-input")
    scheduler = ScheduledOwnerWork(service)
    keys = [scheduler.schedule(turn, request_key=f"part-{i}", request={
        "task": f"Lees meetpunt {i}", "run_at": "now"})["schedule_id"] for i in range(2)]
    assert scheduler.run_once() == "dispatched"
    item = next(row for row in scheduler.list()["schedules"] if row["state"] == "dispatched")
    _succeed(service, _start(service, clock, item["work_id"]), clock, "Eerste meting.")
    original = service.private_return(turn, "poll")["result"]
    assert original["work_id"] == item["work_id"]
    scheduler.schedule(turn, request_key="later", request={"task": "Vergelijk", "after_schedule_id": keys})
    assert service.private_return(turn, "poll")["result"] is None
    clock[0] += timedelta(minutes=11)
    assert service.private_return(turn, "poll")["result"] == original
    identity = {k: original[k] for k in ("work_id", "operation_id")}
    assert service.private_return(turn, "ack", **identity)["status"] == "acknowledged"
    assert service.private_return(turn, "poll")["result"] is None
