"""Strict tool input reaches the existing scheduler without null dependencies."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from datetime import timedelta
import hashlib
from pathlib import Path
import pytest
from jsonschema import validate
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from tests.postgres.test_scheduled_failure_return import database
from tests.postgres.test_private_work_return import setup


def configured(database, label, *, authority_days=7):
    service, turn, clock = setup(database, label, False, authority_days=authority_days)
    root = Path(__file__).resolve().parents[3] / "src/eva"
    source = "bootstrap/delegated_digital_runner.py"
    service.digital_profile = DelegatedDigitalProfile("model:controlled", "a" * 64, "b" * 64,
        ("discover_connector_tools", "use_connector_tool"),
        ((source, hashlib.sha256((root / source).read_bytes()).hexdigest()),))
    return service, turn, clock


def strict_arguments(schedule):
    descriptor = next(t for t in PostgresDelegatedWorkActions.conversation_tools(include_digital=True)
                      if t.name == "schedule_digital_work")
    schema = OpenAIJsonSchemaTransformer(deepcopy(descriptor.input_schema), strict=True).walk()
    assert set(schema["properties"]["schedule"]["required"]) == {
        "task", "run_at", "after_work_id", "after_schedule_id", "repeat_minutes", "repeat_basis", "watch", "after_login", "website_url", "website_action"}
    arguments = {"schedule": {"repeat_minutes": None, "repeat_basis": None, "watch": None, "after_login": None,
                              "website_url": None, "website_action": None, **schedule}}
    validate(arguments, schema)
    return arguments


@pytest.mark.parametrize("dependent", [False, True])
def test_strict_schedule_nulls_reach_scheduler_and_replay_original_call(database, dependent):
    service, turn, clock = configured(database, "schedule-null-" + str(dependent))
    due = (clock[0] + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    predecessor = None
    if dependent:
        predecessor = ScheduledOwnerWork(service).schedule(turn, request_key="parent",
            request={"task": "Write a report", "run_at": due})["schedule_id"]
    request = {"task": "Summarize report", "run_at": None if dependent else due,
               "after_work_id": None, "after_schedule_id": predecessor}
    call = ConversationActionCall("schedule", "schedule_digital_work", strict_arguments(request))
    original = deepcopy(call.arguments)
    actions = PostgresDelegatedWorkActions(database, service)
    receipt = actions.execute(turn, call)
    assert actions.pending(turn) == receipt
    assert actions.execute(turn, call) == receipt
    assert call.arguments == original and receipt.call.arguments == original
    rows = ScheduledOwnerWork(service).list()["schedules"]
    assert len(rows) == (2 if dependent else 1)
    saved = next(r for r in rows if r["schedule_id"] == receipt.output["operation_result"]["schedule_id"])
    assert saved["state"] == "scheduled"
    changed = deepcopy(call.arguments); changed["schedule"].pop("after_work_id")
    with pytest.raises(ConversationConflict, match="changed after admission"):
        actions.execute(turn, ConversationActionCall(call.call_id, call.name, changed))


@pytest.mark.parametrize("both", [False, True])
def test_real_scheduler_still_rejects_missing_time_or_two_dependencies(database, both):
    service, turn, clock = configured(database, "schedule-invalid-" + str(both))
    request = {"task": "Write report", "run_at": None,
               "after_work_id": "work:previous" if both else None,
               "after_schedule_id": "schedule:previous" if both else None}
    call = ConversationActionCall("invalid", "schedule_digital_work", strict_arguments(request))
    with pytest.raises(ValueError, match="at most one predecessor" if both else "requires its UTC time"):
        PostgresDelegatedWorkActions(database, service).execute(turn, call)
    assert ScheduledOwnerWork(service).list()["schedules"] == []


def test_rejected_timer_reaches_owner_work_once_through_the_real_conversation(database, monkeypatch):
    from eva.application.conversation import LivingConversation
    from eva.adapters.postgres.conversation_actions import PostgresConversationActions
    from eva.providers.cronjob_manage import CronjobManageConversation
    from tests.application.test_contact_model import IDENTITY, Model
    from tests.application.test_conversation import _Memory

    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal

    service, original, clock = configured(database, "timer-recovery")
    assert isinstance(service.digital_profile, DelegatedDigitalProfile)
    service.digital_profile = replace(service.digital_profile, capability_ids=("use_connector_tool",))
    turn = replace(original, message_id="message:plan",
                   text="Bereken over een uur hoeveel stoelen nodig zijn voor vier tafels met zes gasten per tafel.")
    journal = PostgresConversationJournal(database, service.conversation_scope)
    journal.admit(turn)
    due = (clock[0] + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    from eva.adapters.postgres.household_triggers import InMemoryHouseholdTriggerStore
    timers = InMemoryHouseholdTriggerStore()
    timer = CronjobManageConversation(timers, clock=lambda: clock[0])
    monkeypatch.setattr(timer, "_load_members", lambda: [
        {"principal_id": turn.principal_id, "status": "active", "role": "gezinshoofd"}])
    worker = PostgresDelegatedWorkActions(database, service)
    routes = PostgresConversationActions(database, external_tools=(timer, worker))

    def choose(t, context):
        last = context["completed_action"]
        if last is None:
            return ConversationActionCall("timer", "cronjob_manage", {
                "execution_mode": "agent", "action": "add", "trigger_kind": "one_shot",
                "prompt": t.text, "fire_at": due,
            })
        assert last.call.name == "schedule_digital_work"
        assert last.call.arguments == {"schedule": {"task": t.text, "run_at": due}}
        assert last.output["operation_result"]["schedule_id"]
        return "De opdracht staat ingepland."

    model = Model(choose)
    flow = LivingConversation(_Memory(), model, IDENTITY, routes, contact_model=model)
    reply = flow.respond(turn)
    assert reply.text == "De opdracht staat ingepland."
    assert len(model.calls) == 2
    saved = worker.pending(turn)
    assert saved is not None
    assert flow.respond(turn).text == "De opdracht staat ingepland."
    assert worker.pending(turn) == saved
    rows = ScheduledOwnerWork(service).list()["schedules"]
    assert len(rows) == 1 and rows[0]["state"] == "scheduled"
    assert timers.list_triggers() == []
    journal.commit_reply(turn, reply)
    operation = saved.output["operation_result"]
    assert isinstance(operation, dict) and rows[0]["schedule_id"] == operation["schedule_id"]

    assert rows[0]["run_at"] == due and rows[0]["task"] == turn.text
    clock[0] += timedelta(hours=1, seconds=-1)
    assert ScheduledOwnerWork(service).run_once() == "idle"
    assert not service.store.list_owned(**service._owner, limit=10)
    clock[0] += timedelta(seconds=1)
    work_id = _restart_after_admission(service, clock, monkeypatch)
    assert service.private_return(turn, "poll")["result"] is None

    output = "Er zijn 24 stoelen nodig."

    def calculate(source, context):
        assert source == turn
        receipt = context["completed_action"]
        if receipt is None:
            return ConversationActionCall("count", "use_connector_tool", {"tables": 4, "guests": 6})
        assert receipt.output["status"] == "verified"
        seats = receipt.output["calculation"]["seats"]
        return f"Er zijn {seats} stoelen nodig."

    background = Model(calculate)
    _run_once(database, service, clock, background, IDENTITY)
    assert len(background.calls) == 2
    assert journal.committed_reply(turn) == reply
    assert timers.list_triggers() == []
    _confirm_private_return(database, service, turn, clock, work_id, output)


def _restart_after_admission(service, clock, monkeypatch):
    from eva.adapters.postgres import scheduled_work
    from tests.postgres.test_scheduled_work_lifecycle import CoordinatorInterrupted

    transition = scheduled_work.transition_timeline_thread

    def interrupt(*args, **kwargs):
        if kwargs.get("event_type") == "SCHEDULED_WORK_ADMITTED":
            raise CoordinatorInterrupted()
        return transition(*args, **kwargs)

    with monkeypatch.context() as crash:
        crash.setattr(scheduled_work, "transition_timeline_thread", interrupt)
        with pytest.raises(CoordinatorInterrupted):
            ScheduledOwnerWork(service).run_once()
    admitted, = service.store.list_owned(**service._owner, limit=10)
    clock[0] += timedelta(seconds=1)
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    row, = ScheduledOwnerWork(service).list()["schedules"]
    assert row["work_id"] == admitted.spec.work_id
    assert ScheduledOwnerWork(service).run_once() == "idle"
    return row["work_id"]


def _run_once(database, service, clock, model, identity):
    from eva.adapters.projection.hindsight import HindsightMemoryEngine
    from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
    from eva.operations.delegated_work_worker import DelegatedWorkWorker
    from eva.providers.mcp_autonomy import _SourceTurnLoader

    from eva.application.conversation import ConversationToolPreparation
    from eva.application.orchestration import ToolDispatchResult, ToolProofObservation
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools

    executions = []

    class Calculator:
        action_names = ("use_connector_tool",)

        async def prepare(self, turn, call):
            return ConversationToolPreparation("fixture.multiply", call.arguments,
                {"seats": 24}, {}, observation_output_key="calculation")

        async def execute(self, request):
            executions.append(request.operation_id)
            self.seats = request.arguments["tables"] * request.arguments["guests"]
            return ToolDispatchResult(True, request.operation_id, {})

        async def observe(self, request, dispatch):
            observation = {"seats": self.seats}
            return ToolProofObservation("verified", observation, {"observation": observation})

    calculator = Calculator()
    tools = PostgresExternalConversationTools(database, calculator, calculator,
        authorize_turn=service.validate_authority)
    authority = SimpleNamespace(scope=service.store.scope, authorize_turn=service.validate_authority)
    runner = DelegatedDigitalRunner(service.store, service.digital_profile,
        source_loader=_SourceTurnLoader(database, authority),
        memory=SimpleNamespace(recall_for_presence=HindsightMemoryEngine._empty_presence),
        model=model, identity=identity, connector_tools=(tools,), clock=lambda: clock[0])
    worker = DelegatedWorkWorker(service.store, runner, worker_id="worker:timer-recovery",
        release=service.digital_profile.release, clock=lambda: clock[0])
    assert asyncio.run(worker.run_once()) == "succeeded"
    assert asyncio.run(worker.run_once()) == "idle"
    assert len(executions) == 1


def _confirm_private_return(database, service, turn, clock, work_id, output):
    from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
    from eva.adapters.postgres.delegated_work import DelegatedWorkConflict, PostgresDelegatedWorkStore
    from eva.application.conversation import ConversationTurn

    clock[0] += timedelta(seconds=4)
    store = PostgresDelegatedWorkStore(database, service.conversation_scope)
    restarted = DelegatedWorkOwnerService(store, **service._owner,
        clock=lambda: clock[0], digital_profile=service.digital_profile)
    stored, = restarted.store.list_owned(**restarted._owner, limit=10)
    assert stored.spec.work_id == work_id and stored.state == "succeeded"
    saved = restarted.store.load(work_id, **restarted._owner).result
    assert saved is not None and saved.output == output
    stranger = ConversationTurn.private(turn.tenant_id, turn.installation_id, "principal:other",
        turn.conversation_id, "message:unrelated", "Is er al een resultaat?", turn.occurred_at)
    with pytest.raises(DelegatedWorkConflict, match="private owner scope"):
        restarted.private_return(stranger, "poll")
    other = replace(turn, conversation_id="dashboard:other")
    with pytest.raises(ValueError, match="private return route unavailable"):
        restarted.private_return(other, "poll")
    result = restarted.private_return(turn, "poll")["result"]
    assert result["work_id"] == work_id and result["output"] == output
    assert result["output_sha256"] == saved.output_sha256
    assert service.private_return(turn, "poll")["result"] is None
    identity = {k: result[k] for k in ("work_id", "operation_id")}
    assert restarted.private_return(turn, "authorize", **identity)["output_sha256"] == saved.output_sha256
    assert restarted.private_return(turn, "ack", **identity)["status"] == "acknowledged"
    assert service.private_return(turn, "ack", **identity)["status"] == "acknowledged"
    clock[0] += timedelta(minutes=11)
    assert service.private_return(turn, "poll")["result"] is None
