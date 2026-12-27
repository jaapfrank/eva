"""One physical blocker, independent reads and a single private handoff."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter, HomeAssistantHouseholdTool
from eva.adapters.postgres.background_work_progress import load_work_progress
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work import DelegatedWorkConflict, PostgresDelegatedWorkStore
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.projection.hindsight import HindsightMemoryEngine
from eva.application.conversation import ConversationActionCall, GroundedReply
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.operations.delegated_work_worker import DelegatedWorkWorker
from eva.providers.mcp_autonomy import _SourceTurnLoader
from tests.application.test_contact_model import IDENTITY, Model
from tests.postgres.test_delegated_work_store import principal_bindings
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_scheduled_tool_nullability import configured

READ = "read_home_assistant_inventory"
SAVE = "save_work_progress"


@pytest.mark.parametrize("event", ["normal", "budget", "stop", "revoke", "deadline"])
def test_finish_independent_steps_before_requesting_a_choice(database, event, monkeypatch):
    service, original, clock = configured(database, "blocked-" + event)
    assert isinstance(service.digital_profile, DelegatedDigitalProfile)
    profile = replace(service.digital_profile, capability_ids=(READ, SAVE),
        maximum_model_runs=12, maximum_completed_model_responses=12,
        maximum_tool_calls=4 if event == "budget" else 6)
    service.digital_profile = profile
    turn = replace(original, message_id="message:pair", text=(
        "Koppel de nieuwe schakelaar. Controleer ook de kamer en het bestaande apparaat."))
    journal = PostgresConversationJournal(database, service.conversation_scope)
    journal.admit(turn)
    contact = GroundedReply(turn.conversation_id, turn.message_id, "Ik controleer het.", (),
                            turn.occurred_at, "controlled")
    journal.commit_reply(turn, contact)
    assert service.private_return(turn, "poll")["result"] is None
    work_id = service.execute("digital", turn, task=turn.text, request_key="one")["work"]["work_id"]
    spec = service.store.load(work_id, **service._owner).spec
    reads = []
    blocker = {"id": "pair", "state": "blocked", "title": "Koppelen",
               "evidence": "Knop op de nieuwe schakelaar moet worden ingedrukt."}
    question = "Kun je de koppelknop op de nieuwe schakelaar indrukken?"
    sections = ["entities", "areas", "devices"]
    titles = {"areas": "Kamer", "devices": "Apparaat"}
    values = {"areas": "Berging", "devices": "Plafondlamp"}
    inventory = {"captured_at": "fixture", "coverage": {},
        "areas": [{"area_id": "storage", "name": values["areas"]}],
        "entities": [{"entity_id": "light.ceiling", "domain": "light", "state": "off"}],
        "devices": [{"device_id": "lamp", "name": values["devices"], "area_id": "storage"}]}

    async def read(**kwargs):
        reads.append(kwargs["section"])
        return HomeAssistantAdminAdapter._household_page(inventory, **kwargs)

    admin = HomeAssistantAdminAdapter(base_url="https://controller.example", token="fixture")
    monkeypatch.setattr(admin, "household_page", read)

    class Inventory(HomeAssistantHouseholdTool):
        async def execute(self, request):
            return await super().execute(request)

        async def observe(self, request, dispatch):
            return await super().observe(request, dispatch)

    def lookup(section):
        return ConversationActionCall("read-" + section, READ, {"section": section, "area_id": "",
            "offset": 0, "snapshot_sha256": "", "automation_ids": []})

    observations = {}

    def choose(current, context):
        assert current == turn
        assert service.private_return(turn, "poll")["result"] is None
        latest = context["completed_action"]
        if latest is None:
            return lookup("entities")
        if latest.call.name == READ:
            key = latest.call.arguments["section"]
            if key != "entities":
                row, = latest.output["inventory"]["items"]
                observations[key] = row
                if key == "devices":
                    assert row["area_id"] == observations["areas"]["area_id"]
            steps: list[Any] = [blocker] + [{"id": name, "title": titles[name],
                "state": "done" if name in observations else "pending",
                "evidence": observations[name]["name"] if name in observations else ""} for name in titles]
            return ConversationActionCall("save-" + key, SAVE,
                {"steps": steps, "handoff": blocker["evidence"]})
        if context["available_actions"] == (READ,):
            assert any("Eén laatste controle" in item for item in context["self_context"])
            if len(reads) == 2:
                if event == "stop":
                    service.store.request_stop(work_id, now=clock[0], **service._owner)
                elif event == "deadline":
                    clock[0] += timedelta(seconds=profile.timeout_seconds)
                elif event == "revoke":
                    with database.begin() as conn:
                        assert conn.execute(sa.update(principal_bindings).where(
                            principal_bindings.c.tenant_id == service.store.scope.tenant_id,
                            principal_bindings.c.principal_binding_id == service.principal_binding_id
                        ).values(status="revoked")).rowcount == 1
            return lookup("devices" if "areas" in observations else "areas")
        if "devices" in observations:
            return f'De {observations["devices"]["name"]} staat in de {observations["areas"]["name"]}. ' + question
        if "areas" in observations:
            return f'De {observations["areas"]["name"]} is gevonden. Het apparaat is nog niet gecontroleerd. ' + question
        return "Koppelen is nog niet gelukt. " + question

    model = Model(choose)

    def restart():
        store = PostgresDelegatedWorkStore(database, service.store.scope, failure_report_clock=lambda: clock[0])
        owner = DelegatedWorkOwnerService(store, **service._owner, digital_profile=profile, clock=lambda: clock[0])
        authority = SimpleNamespace(scope=store.scope, authorize_turn=owner.validate_authority)
        inventory_tool = Inventory(admin)
        tool = PostgresExternalConversationTools(database, inventory_tool, inventory_tool,
            authorize_turn=owner.validate_authority)
        runner = DelegatedDigitalRunner(store, profile, source_loader=_SourceTurnLoader(database, authority),
            memory=SimpleNamespace(recall_for_presence=HindsightMemoryEngine._empty_presence),
            model=model, identity=IDENTITY, connector_tools=(tool,), clock=lambda: clock[0])
        return owner, DelegatedWorkWorker(store, runner, worker_id="worker:blocked",
            release=profile.release, clock=lambda: clock[0])

    clock[0] += timedelta(seconds=1)
    owner, worker = restart()
    if event == "normal":
        assert asyncio.run(worker.run_once(fault_after="after_claim")) == "crashed_before_call"
        assert not reads and not model.calls
        clock[0] += timedelta(seconds=31)
        owner, worker = restart()
    result = asyncio.run(worker.run_once())
    complete_checks = event == "normal"
    assert reads == (sections if complete_checks else sections[:2]), (result, len(model.calls))
    progress = load_work_progress(database, spec)
    assert progress and progress["steps"][0] == blocker
    assert progress["revision"] == (3 if complete_checks else 2)
    assert progress["steps"][1]["evidence"] == values["areas"]
    assert progress["steps"][2]["state"] == ("done" if complete_checks else "pending")
    assert journal.committed_reply(turn) == contact
    if event == "revoke":
        assert result == "ambiguous"
        with pytest.raises(DelegatedWorkConflict):
            owner.private_return(turn, "poll")
        assert asyncio.run(worker.run_once()) == "idle"
        return
    owner, worker = restart()
    assert asyncio.run(worker.run_once()) == "idle"
    saved = owner.store.load(work_id, **owner._owner)
    assert not saved.result and saved.usage and saved.usage.tool_calls == 2 * len(reads)
    receipt = owner.private_return(turn, "poll")["result"]
    if event == "stop":
        assert result == "stopped" and receipt is None
        return
    if event == "deadline":
        assert result == "ambiguous" and receipt["outcome"] == "ambiguous"
    else:
        assert result == "failed" and saved.error_code == "incomplete_work"
        assert receipt["outcome"] == "failed" and receipt["output"].count(question) == 1
        assert values["areas"] in receipt["output"]
        assert (values["devices"] in receipt["output"]) == complete_checks
        if not complete_checks:
            assert "nog niet gecontroleerd" in receipt["output"]
    assert owner.private_return(turn, "ack", work_id=work_id, operation_id=receipt["operation_id"])["status"] == "acknowledged"
    assert restart()[0].private_return(turn, "poll")["result"] is None
    assert reads == (sections if complete_checks else sections[:2])
