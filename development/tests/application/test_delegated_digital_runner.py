"""Real conversation loop with controlled model/tools; no external/model traffic."""
import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
import threading

import pytest

from eva.application.cancellation import check_cancellation
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict,
    ConversationModelResult, ConversationModelUsage, ConversationTurn, IdentityProfile, LivingConversation,
)
from eva.application.background_execution import background_execution_namespace
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work import _validate_usage
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
from eva.contracts.canonical_json import canonical_sha256
from tests.application.test_conversation import _Memory

NOW = datetime(2026, 9, 23, 12, tzinfo=UTC)

class Journal:
    def __init__(self): self.usages = []
    def begin_model_request(self, turn): return str(len(self.usages))
    def complete_model_request(self, turn, request, usage): self.usages.append(usage)
    def model_usage(self, turn): return ConversationModelUsage.aggregate(tuple(self.usages))

class Store:
    _engine = None
    stopped = False
    def authorize_tool_dispatch(self, call):
        if self.stopped: raise ConversationConflict("work stopped")

class Tools:
    action_names = ("discover_connector_tools", "use_connector_tool")
    def __init__(self):
        self.started = threading.Event(); self.release = threading.Event(); self.calls = []
    def available_for(self, turn): return True
    def active_context(self, turn): return ()
    def pending(self, turn, *, step_index): return None
    def execute(self, turn, call, *, step_index):
        from eva.application.background_execution import authorize_background_dispatch
        authorize_background_dispatch(turn)
        self.calls.append((turn, call.name, step_index, background_execution_namespace(turn)))
        if step_index == 0:
            self.started.set()
            while not self.release.wait(.01): check_cancellation()
        check_cancellation()
        return ConversationActionReceipt(call, {"status":"verified", "result":"read back"})

class Model:
    def generate(self, turn, identity, memory, recent_messages, **kwargs):
        assert any("Compare the documents" in x for x in kwargs['self_context'])
        completed = kwargs.get('completed_action')
        name = "discover_connector_tools" if completed is None else (
            "use_connector_tool" if completed.call.name == "discover_connector_tools" else None)
        return ConversationModelResult(None if name else "The comparison was stored and read back.",
            "controlled", None if name is None else ConversationActionCall(name, name, {}),
            usage=ConversationModelUsage.measured(tool_calls=0 if name is None else 1,
                                                  input_tokens=30, output_tokens=10))

@pytest.fixture(autouse=True)
def controlled_persistence(monkeypatch):
    """Keep these loop tests independent of PostgreSQL-only optional features."""
    from types import SimpleNamespace
    import eva.bootstrap.delegated_digital_runner as module
    import eva.adapters.postgres.work_corrections as corrections
    empty = lambda *args: SimpleNamespace(action_names=(), available_for=lambda turn: False)
    monkeypatch.setattr(module, "BackgroundWorkProgress", empty)
    monkeypatch.setattr(module, "ComponentImprovementActions", empty)
    monkeypatch.setattr(module, "load_work_progress", lambda *args: None)
    monkeypatch.setattr(corrections, "work_corrections", lambda *args: ())


def fixture():
    source = ConversationTurn.private("tenant", "install", "owner", "chat", "message",
                                      "Compare the documents", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    root = Path(__file__).resolve().parents[3] / "src/eva"
    name = "bootstrap/delegated_digital_runner.py"
    profile = DelegatedDigitalProfile("model:test", "a"*64, "b"*64, Tools.action_names,
        ((name, hashlib.sha256((root/name).read_bytes()).hexdigest()),))
    spec = profile.build_spec(source={k:getattr(source,k) for k in (
        "tenant_id","installation_id","principal_id","conversation_id","message_id")} |
        {"audience":{"kind":"private_person","principal_id":"owner"}},
        source_ingress_sha256=canonical_sha256(PostgresConversationJournal._ingress_data(source)),
        work_id="work:one",episode_id="episode:one",generation=1,parent_task_id="task:one",
        owner_principal_id="owner",principal_binding_id="binding:one",task="Compare the documents",
        created_at=NOW,deadline=NOW+timedelta(seconds=300))
    store,tools,journal=Store(),Tools(),Journal()
    identity=IdentityProfile("Eva", "Helpful", ("Be honest",))
    runner=DelegatedDigitalRunner(store, profile, source_loader=lambda _:source, memory=_Memory(),
        model=Model(),identity=identity,connector_tools=(tools,),journal_factory=lambda *_:journal,clock=lambda:NOW)
    return source,spec,store,tools,journal,runner,identity

def test_two_tool_steps_finish_while_foreground_conversation_continues():
    async def run():
        source,spec,store,tools,journal,runner,identity=fixture()
        task=asyncio.create_task(runner.run(spec,call_id="call:one"))
        assert await asyncio.to_thread(tools.started.wait,2)
        class Contact:
            def generate(self,*args,**kwargs):return ConversationModelResult("Goed, dank je!", "controlled")
        reply=await asyncio.wait_for(asyncio.to_thread(LivingConversation(_Memory(),Contact(),identity).respond,
            ConversationTurn.private("tenant","install","owner","chat","other","Hoe gaat het?",source.occurred_at)),2)
        assert reply.text=="Goed, dank je!" and not task.done()
        tools.release.set();outcome=await asyncio.wait_for(task,3)
        assert outcome.status=="succeeded",outcome
        assert [c[2] for c in tools.calls]==[0,1]
        assert all(c[0]==source and c[3] for c in tools.calls)
        assert outcome.usage.completed_model_responses==3 and outcome.usage.tool_calls==2
        assert outcome.usage.cost_usd_micros is None
        _validate_usage(spec,outcome.usage,successful=True)
    asyncio.run(run())

@pytest.mark.parametrize("verify_result", [True, False])
def test_completed_plan_requires_current_verification_without_repeating_work(monkeypatch, verify_result):
    import eva.bootstrap.delegated_digital_runner as module

    source, spec, store, tools, journal, runner, identity = fixture()
    tools.release.set()
    monkeypatch.setattr(module, "load_work_progress", lambda *args: {
        "work_id": spec.work_id, "revision": 36,
        "steps": [{"state": "done"}],
    })

    class FinishSavedResult:
        responses = 0
        def generate(self, *args, **kwargs):
            self.responses += 1
            guidance = any("ontbrekende actuele controle" in item
                           for item in kwargs["self_context"])
            read = (verify_result and guidance
                    and kwargs.get("completed_action") is None)
            call = ConversationActionCall("verify-existing", "use_connector_tool", {
                "operation": "read", "path": "/existing-result.md",
            }) if read else None
            return ConversationModelResult(None if call else "The saved result is ready.",
                "controlled", call, usage=ConversationModelUsage.measured(
                    input_tokens=30, output_tokens=10, tool_calls=int(call is not None)))

    model = FinishSavedResult()
    runner.model = model
    outcome = asyncio.run(runner.run(spec, call_id="call:finish-saved"))
    if verify_result:
        assert outcome.status == "succeeded", outcome
        assert outcome.result.output == "The saved result is ready."
        assert [item[1] for item in tools.calls] == ["use_connector_tool"]
        assert outcome.usage.completed_model_responses == model.responses == 3
        assert outcome.usage.tool_calls == 1
        _validate_usage(spec, outcome.usage, successful=True)
    else:
        assert outcome.status == "incomplete_work", outcome
        assert outcome.result is None and not tools.calls
        assert outcome.usage.completed_model_responses == model.responses == 2

@pytest.mark.parametrize("verify_result", [True, False])
def test_restored_invalid_read_keeps_context_without_poisoning_current_verification(monkeypatch, verify_result):
    import eva.bootstrap.delegated_digital_runner as module
    from eva.adapters.postgres.connector_results import READER_PREFIX

    source, spec, store, tools, journal, runner, identity = fixture()
    restored = ConversationActionReceipt(ConversationActionCall(
        "old-invalid-reader", "use_connector_tool", {"tool_id": READER_PREFIX + "old"}), {
        "status": "selection_invalid", "source": "stored_connector_result",
        "external_state_verified": False,
    })
    saved = {0: restored}
    tools.pending = lambda turn, step_index: saved.get(step_index)
    monkeypatch.setattr(module, "load_work_progress", lambda *args: {
        "work_id": "work:previous", "revision": 36, "steps": [{"state": "done"}],
    })

    def verify(turn, call, *, step_index):
        from eva.application.background_execution import authorize_background_dispatch
        authorize_background_dispatch(turn)
        assert step_index == 1 and call.call_id == "current-read"
        tools.calls.append((turn, call.name, step_index, background_execution_namespace(turn)))
        receipt = ConversationActionReceipt(call, {"status": "verified", "result": "existing result read back"})
        saved[step_index] = receipt
        return receipt
    tools.execute = verify

    class VerifyExisting:
        responses = 0
        def generate(self, *args, **kwargs):
            self.responses += 1
            recovered = kwargs.get("completed_action")
            assert recovered is not None
            # Restored raw failure still reaches the model as historical context.
            if recovered.call.call_id == "old-invalid-reader":
                assert recovered.output["status"] == "selection_invalid"
            read = verify_result and recovered.call.call_id == "old-invalid-reader"
            call = ConversationActionCall("current-read", "use_connector_tool", {
                "operation": "read", "path": "/existing-result.md",
            }) if read else None
            return ConversationModelResult(None if call else "The saved result is ready.",
                "controlled", call, usage=ConversationModelUsage.measured(
                    input_tokens=30, output_tokens=10, tool_calls=int(call is not None)))

    model = VerifyExisting()
    runner.model = model
    outcome = asyncio.run(runner.run(spec, call_id="call:restored-context"))
    assert restored.output["status"] == "selection_invalid"
    assert restored is saved[0]
    if verify_result:
        assert outcome.status == "succeeded", outcome
        assert len(tools.calls) == 1 and tools.calls[0][2] == 1
        assert outcome.usage.completed_model_responses == model.responses == 2
        assert outcome.usage.tool_calls == 1
        _validate_usage(spec, outcome.usage, successful=True)
    else:
        assert outcome.status == "incomplete_work", outcome
        assert outcome.result is None and not tools.calls
        assert outcome.usage.completed_model_responses == model.responses == 2

@pytest.mark.parametrize("evidence", ["same_execution", "invalid_only", "other_execution"])
def test_resume_uses_verified_same_execution_evidence_without_replaying_effects(monkeypatch, evidence):
    import eva.bootstrap.delegated_digital_runner as module
    from eva.adapters.postgres.connector_results import READER_PREFIX
    from eva.application.background_execution import BackgroundExecutionScope, background_execution

    source, spec, store, tools, journal, runner, identity = fixture()
    invalid = ConversationActionReceipt(ConversationActionCall(
        "old-invalid-reader", "use_connector_tool", {"tool_id": READER_PREFIX + "old"}), {
        "status": "selection_invalid", "source": "stored_connector_result",
        "external_state_verified": False,
    })
    verified = ConversationActionReceipt(ConversationActionCall(
        "saved-result-readback", "use_connector_tool", {"path": "/existing-result.md"}), {
        "status": "verified", "result": "saved result independently read back",
    })
    with background_execution(BackgroundExecutionScope(source, spec.execution_id)):
        namespace = background_execution_namespace(source)
    saved = {(namespace, 0): invalid}
    if evidence != "invalid_only":
        result_namespace = namespace if evidence == "same_execution" else namespace + ":other"
        saved[(result_namespace, 1)] = verified
    tools.pending = lambda turn, step_index: saved.get((background_execution_namespace(turn), step_index))
    monkeypatch.setattr(module, "load_work_progress", lambda *args: {
        "work_id": "work:previous", "revision": 36, "steps": [{"state": "done"}],
    })

    class DeliverSavedResult:
        responses = 0
        def generate(self, *args, **kwargs):
            self.responses += 1
            recovered = kwargs["completed_action"]
            assert recovered is (verified if evidence == "same_execution" else invalid)
            return ConversationModelResult("The saved result is ready.", "controlled",
                usage=ConversationModelUsage.measured(input_tokens=30, output_tokens=10, tool_calls=0))

    model = DeliverSavedResult()
    runner.model = model
    outcome = asyncio.run(runner.run(spec, call_id="call:recover-result"))
    assert tools.calls == []
    assert outcome.usage.tool_calls == 0
    assert invalid.output["status"] == "selection_invalid"
    if evidence == "same_execution":
        assert outcome.status == "succeeded", outcome
        assert outcome.result.output == "The saved result is ready."
        assert outcome.usage.completed_model_responses == model.responses == 1
        _validate_usage(spec, outcome.usage, successful=True)
    else:
        assert outcome.status == "incomplete_work", outcome
        assert outcome.result is None
        assert outcome.usage.completed_model_responses == model.responses == 2


def test_outer_cancel_waits_for_connector_cleanup_without_second_step():
    async def run():
        _,spec,_,tools,_,runner,_=fixture()
        task=asyncio.create_task(runner.run(spec,call_id="call:cancel"))
        assert await asyncio.to_thread(tools.started.wait,2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(task,3)
        assert len(tools.calls)==1
    asyncio.run(run())


@pytest.mark.parametrize("idle", [True, False])
def test_programming_cleanup_failure_returns_failed_outcome_with_usage(monkeypatch, idle):
    import eva.bootstrap.delegated_digital_runner as module
    closes = []

    class FailedCleanup:
        action_names = ()
        def __init__(self, *args): pass
        def available_for(self, turn): return False
        def verify_idle(self): return idle
        def close(self):
            closes.append(True)
            raise RuntimeError("private cleanup detail")

    monkeypatch.setattr(module, "ProgrammingActions", FailedCleanup)
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:cleanup-failure"))
    assert outcome.status == "internal_error" and outcome.result is None
    assert outcome.usage.completed_model_responses == 3
    assert outcome.usage.input_tokens == 90 and outcome.usage.output_tokens == 30
    assert outcome.usage.tool_calls == 2 and closes == [True]
    assert outcome.failure_report is None
    assert outcome.error_fingerprint == hashlib.sha256(
        b"programming_cleanup:RuntimeError:private cleanup detail").hexdigest()
    _validate_usage(spec, outcome.usage, successful=False)


def test_outer_cancellation_survives_programming_cleanup_failure(monkeypatch):
    import eva.bootstrap.delegated_digital_runner as module

    class FailedCleanup:
        action_names = ()
        def __init__(self, *args): pass
        def available_for(self, turn): return False
        def verify_idle(self): return True
        def close(self): raise RuntimeError("cleanup unavailable")

    monkeypatch.setattr(module, "ProgrammingActions", FailedCleanup)

    async def run():
        _, spec, _, tools, _, runner, _ = fixture()
        task = asyncio.create_task(runner.run(spec, call_id="call:cancel-cleanup"))
        assert await asyncio.to_thread(tools.started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert len(tools.calls) == 1
    asyncio.run(run())


def test_revoked_job_stops_between_tool_steps():
    async def run():
        _,spec,store,tools,_,runner,_=fixture()
        task=asyncio.create_task(runner.run(spec,call_id="call:stop"))
        assert await asyncio.to_thread(tools.started.wait,2)
        store.stopped=True
        tools.release.set()
        outcome=await asyncio.wait_for(task,3)
        assert outcome.result is None
        assert len(tools.calls)==1
    asyncio.run(run())


def test_copied_release_hash_cannot_expand_grant():
    _,spec,_,tools,_,runner,_=fixture()
    forged=spec.model_copy(update={"grant":spec.grant.model_copy(update={"maximum_tool_calls":32})})
    outcome=asyncio.run(runner.run(forged,call_id="call:forged"))
    assert outcome.result is None and not tools.calls


def test_stop_guard_is_checked_at_external_dispatch(monkeypatch):
    from types import SimpleNamespace
    import eva.adapters.postgres.external_conversation_tools as module
    from eva.application.background_execution import BackgroundExecutionScope, background_execution
    source,_,_,_,_,_,_=fixture()
    calls=[]
    class Provider:
        async def execute(self,request):calls.append(request)
    monkeypatch.setattr(module,'PostgresConversationJournal',lambda *_:SimpleNamespace(admit_dispatch=lambda *_:None))
    monkeypatch.setattr(module,'VerifiedToolOrchestrator',lambda timeline,provider:provider)
    tool=module.PostgresExternalConversationTools(None,SimpleNamespace(action_names=('use_connector_tool',)),Provider())
    def revoked(turn):raise ConversationConflict('stopped after prepare')
    with background_execution(BackgroundExecutionScope(source,'work:stop',revoked)):
        with pytest.raises(ConversationConflict,match='stopped after prepare'):
            asyncio.run(tool._orchestrator(source,None).execute(SimpleNamespace(operation_id='operation:test')))
    assert not calls


def test_foreground_returns_receipt_without_polling_digital_work():
    source,_,_,_,_,_,identity=fixture()
    calls=[]
    class Actions:
        action_names=("start_digital_work","get_delegated_work")
        def pending(self,turn):return None
        def active_context(self,turn):return ()
        def available_action_names(self,turn):return self.action_names
        def continuation_action_names(self,turn):return self.action_names
        def execute(self,turn,call):
            calls.append(call.name)
            return ConversationActionReceipt(call,{"status":"verified","work_id":"work:one"})
    class Contact:
        def generate(self,*args,**kwargs):
            if kwargs['completed_action'] is None:
                return ConversationModelResult(None,"contact",ConversationActionCall("admit","start_digital_work",{"task":"Compare the documents"}))
            assert kwargs['available_actions']==()
            return ConversationModelResult("Ik ga ermee aan de slag.","contact")
    class Slow:
        def generate(self,*args,**kwargs):raise AssertionError("receipt should stay on contact model")
    reply=LivingConversation(_Memory(),Slow(),identity,Actions(),contact_model=Contact()).respond(source)
    assert reply.text=="Ik ga ermee aan de slag."
    assert calls==["start_digital_work"]


def test_resume_reuses_verified_first_step_instead_of_repeating_effect():
    async def run():
        source,spec,store,tools,_,runner,_=fixture()
        saved={}
        execute=tools.execute
        def persist(turn,call,*,step_index):
            receipt=execute(turn,call,step_index=step_index)
            saved[(background_execution_namespace(turn),step_index)]=receipt
            if step_index==0:store.stopped=True
            return receipt
        tools.execute=persist
        tools.pending=lambda turn,step_index: saved.get((background_execution_namespace(turn),step_index))
        tools.release.set()
        first=await runner.run(spec,call_id="call:first")
        assert first.result is None and len(tools.calls)==1
        store.stopped=False
        runner.journal_factory=lambda *_:Journal()
        resumed=spec.model_copy(update={"work_id":"work:second-attempt","generation":2,"parent_task_id":spec.work_id})
        result=await runner.run(resumed,call_id="call:resume")
        assert result.status=="succeeded",result
        assert [call[2] for call in tools.calls]==[0,1]
        assert tools.calls[0][3]==tools.calls[1][3]
        assert result.usage.tool_calls == 1
    asyncio.run(run())


@pytest.mark.parametrize("interruption, expected", [
    (None, "provider_unavailable"),
    ("cancel", "cancelled"),
    ("deadline", "timed_out"),
])
def test_gateway_transport_failure_is_sanitized_without_retry(monkeypatch, interruption, expected):
    from urllib.error import URLError
    from eva.adapters.connectors import mcp_gateway as gateway
    from eva.application.background_execution import authorize_background_dispatch

    _, spec, _, tools, _, runner, _ = fixture()
    cancellation = threading.Event()
    original = URLError("https://private-host.invalid/?token=private-secret")
    requests = []
    def fail(request, **kwargs):
        requests.append(request)
        if interruption == "cancel":
            cancellation.set()
        if interruption == "deadline":
            runner.clock = lambda: NOW + timedelta(days=1)
        raise original
    monkeypatch.setattr(gateway.urllib_request, "urlopen", fail)
    adapter = gateway.McpGatewayToolAdapter.__new__(gateway.McpGatewayToolAdapter)
    adapter._config = gateway.McpGatewayConfig("http://gateway.invalid", "secret", allow_plain_http=True)
    def execute(turn, call, *, step_index):
        authorize_background_dispatch(turn)
        tools.calls.append((call.name, step_index))
        return adapter._request_json("GET", "/tools", None)
    tools.execute = execute
    outcome = asyncio.run(runner.run(spec, call_id="call:unavailable", cancellation_event=cancellation))
    assert outcome.status == expected
    assert outcome.result is None
    assert len(requests) == len(tools.calls) == 1
    assert outcome.usage.completed_model_responses == 1
    assert outcome.usage.tool_calls == 1
    assert outcome.usage.input_tokens == 30
    assert outcome.error_fingerprint == hashlib.sha256(
        b"McpGatewayUnavailable:MCP gateway request failed"
    ).hexdigest()


def test_saved_procedure_read_can_continue_to_a_verified_connector_action():
    from dataclasses import replace
    from eva.application.background_execution import authorize_background_dispatch
    source, old_spec, store, _, journal, runner, _ = fixture()
    calls = []
    class ProcedureTools:
        action_names = ("list_reusable_procedures", "resolve_reusable_procedure", "use_connector_tool")
        def available_for(self, turn): return True
        def active_context(self, turn): return ()
        def pending(self, turn, *, step_index): return None
        def execute(self, turn, call, *, step_index):
            calls.append(call.name)
            if call.name != "list_reusable_procedures": authorize_background_dispatch(turn)
            if call.name == "list_reusable_procedures":
                output = {"contract": "ProcedureReferenceAction/v1", "status": "candidates", "candidates": [{"document_id": "saved"}]}
            elif call.name == "resolve_reusable_procedure":
                output = {"contract": "ProcedureReferenceAction/v1", "status": "resolved", "references": [{"untrusted_content": "Compare both totals."}]}
            else: output = {"status": "verified", "result": "Comparison saved and read back"}
            return ConversationActionReceipt(call, output)
    class ProcedureModel:
        def generate(self, turn, identity, memory, recent_messages, **kwargs):
            index = len(calls)
            if index == 2:
                assert kwargs['completed_action'].output['operation_result']['references'][0]['untrusted_content'] == "Compare both totals."
            name = ProcedureTools.action_names[index] if index < 3 else None
            if name: assert name in kwargs['available_actions']
            return ConversationModelResult(None if name else "Comparison complete.", "controlled",
                None if name is None else ConversationActionCall(str(index), name, {}),
                usage=ConversationModelUsage.measured(tool_calls=int(name is not None), input_tokens=30, output_tokens=10))
    profile = replace(runner.profile, capability_ids=ProcedureTools.action_names)
    spec = profile.build_spec(source=old_spec.source.model_dump(mode="json"), source_ingress_sha256=old_spec.source_ingress_sha256,
        work_id=old_spec.work_id, episode_id=old_spec.episode_id, generation=1, parent_task_id=old_spec.parent_task_id,
        owner_principal_id=old_spec.owner_principal_id, principal_binding_id=old_spec.principal_binding_id,
        task=old_spec.task, created_at=NOW, deadline=NOW+timedelta(seconds=300))
    runner.profile, runner.connector_tools, runner.model = profile, (ProcedureTools(),), ProcedureModel()
    outcome = asyncio.run(runner.run(spec, call_id="call:procedure"))
    assert outcome.status == "succeeded", outcome
    assert calls == list(ProcedureTools.action_names)
    assert outcome.usage.tool_calls == 2


def test_procedure_discovery_or_missing_source_is_not_completed_task_evidence():
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions, _has_completed_tool_evidence
    def receipt(name, status, **extra):
        return BackgroundConnectorActions._receipt(ConversationActionReceipt(
            ConversationActionCall("read", name, {}), {"contract": "ProcedureReferenceAction/v1", "status": status, **extra}))
    assert not _has_completed_tool_evidence([receipt("list_reusable_procedures", "candidates")])
    assert not _has_completed_tool_evidence([receipt("resolve_reusable_procedure", "unavailable")])
    assert not _has_completed_tool_evidence([receipt("resolve_reusable_procedure", "resolved", references=[])])
    assert _has_completed_tool_evidence([receipt("resolve_reusable_procedure", "resolved", references=[{"untrusted_content": "Read data"}])])


def test_designation_requires_a_verified_reference_before_counting_completion():
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions, _has_completed_tool_evidence
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
    call = ConversationActionCall("save-reference", "designate_reusable_procedure", {})
    def receipt(status, **fields):
        return BackgroundConnectorActions._receipt(ConversationActionReceipt(call,
            {"contract": "ProcedureReferenceAction/v1", "status": status, **fields}))
    assert not _has_completed_tool_evidence([receipt("designated")])
    assert not _has_completed_tool_evidence([receipt("unavailable")])
    assert _has_completed_tool_evidence([receipt("designated", reference={"document_id": "verified-save-reference"})])


@pytest.mark.parametrize("limit", ["input", "output", "models", "request_admission", "input_at_limit"])
def test_exhausted_attempt_is_budget_failure_with_preserved_usage(monkeypatch, limit):
    from types import SimpleNamespace
    from eva.application.conversation import ConversationExecutionLimitReached
    import eva.bootstrap.delegated_digital_runner as module
    import eva.adapters.postgres.work_corrections as corrections

    source, spec, store, tools, journal, runner, _ = fixture()
    store._engine = None
    actual = SimpleNamespace(measurement="measured",
        model_attempts=spec.grant.maximum_model_runs + 1 if limit == "models" else 5,
        input_tokens=66910 if limit == "input" else 60,
        output_tokens=spec.grant.maximum_output_tokens + 1 if limit == "output" else 521)
    if limit == "input_at_limit":
        actual.input_tokens = spec.grant.maximum_input_tokens
    journal.model_usage = lambda turn: actual
    monkeypatch.setattr(module, "BackgroundWorkProgress", lambda *a: SimpleNamespace(action_names=()))
    monkeypatch.setattr(module, "ComponentImprovementActions", lambda *a: SimpleNamespace(action_names=()))
    monkeypatch.setattr(corrections, "work_corrections", lambda *a: ())

    class ControlledConversation:
        def __init__(self, *args): pass
        def respond(self, turn, *, before_step, model_journal):
            if limit == "request_admission":
                raise ConversationExecutionLimitReached("conversation request limit reached")
            before_step(turn, actual)
            if limit == "input_at_limit":
                from eva.application.background_execution import background_model_output_limit
                background_model_output_limit(turn)
            raise AssertionError("exhausted checkpoint must not continue")

    monkeypatch.setattr(module, "LivingConversation", ControlledConversation)
    repairs = []
    runner.failure_observer = lambda *args: repairs.append(type(args[-1]).__name__)
    outcome = asyncio.run(runner.run(spec, call_id="call:budget"))
    assert repairs == []
    assert outcome.status == "budget_exceeded"
    assert outcome.result is None and outcome.retryable is False
    assert outcome.usage.completed_model_responses == actual.model_attempts
    assert outcome.usage.input_tokens == actual.input_tokens
    assert outcome.usage.output_tokens == actual.output_tokens
    assert outcome.usage.cost_usd_micros is None
    assert not tools.calls


@pytest.mark.parametrize("statuses, expected", [
    (["execution_failed"], False),
    (["execution_completed", "execution_failed"], False),
    (["execution_failed", "execution_completed"], True),
    (["execution_completed"], True),
])
def test_failed_procedure_is_not_hidden_by_preparation_or_saved_report(statuses, expected):
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions, _has_completed_tool_evidence
    def saved(identifier):
        return ConversationActionReceipt(ConversationActionCall(identifier, "save_workspace_document", {}),
                                         {"status": "verified"})
    receipts = [saved("prepare")]
    for index, status in enumerate(statuses):
        receipts.append(BackgroundConnectorActions._receipt(ConversationActionReceipt(
            ConversationActionCall(str(index), "run_reusable_procedure", {}),
            {"contract": "ProcedureReferenceAction/v1", "status": status})))
    receipts.append(saved("report"))
    assert _has_completed_tool_evidence(receipts) is expected


def test_unfinished_tool_execution_returns_actionable_incomplete_state(monkeypatch):
    from types import SimpleNamespace
    import eva.bootstrap.delegated_digital_runner as module
    import eva.adapters.postgres.work_corrections as corrections
    source, spec, store, tools, journal, runner, _ = fixture()
    monkeypatch.setattr(module, "BackgroundWorkProgress", lambda *a: SimpleNamespace(action_names=()))
    monkeypatch.setattr(module, "ComponentImprovementActions", lambda *a: SimpleNamespace(action_names=()))
    monkeypatch.setattr(module, "load_work_progress", lambda *a: None)
    monkeypatch.setattr(corrections, "work_corrections", lambda *a: ())
    class ControlledConversation:
        def __init__(self, memory, model, identity, actions): self.actions = actions
        def respond(self, turn, *, before_step, model_journal):
            self.actions.receipts.extend([
                ConversationActionReceipt(ConversationActionCall("save", "save_workspace_document", {}),
                                          {"status": "verified"}),
                module.BackgroundConnectorActions._receipt(ConversationActionReceipt(
                    ConversationActionCall("run", "run_reusable_procedure", {}),
                    {"contract": "ProcedureReferenceAction/v1", "status": "execution_failed"}))])
            return SimpleNamespace(text="The procedure failed.")
    monkeypatch.setattr(module, "LivingConversation", ControlledConversation)
    outcome = asyncio.run(runner.run(spec, call_id="call:failed-procedure"))
    assert outcome.status == "incomplete_work"
    assert outcome.result is None and outcome.retryable is False
    assert outcome.usage.measurement == "unmeasured"


def test_reading_previous_result_does_not_complete_the_new_assignment():
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence
    read = ConversationActionReceipt(ConversationActionCall("prior", "get_delegated_work", {"work_id": "work:prior"}),
        {"status": "verified", "operation_result": {"work": {"state": "succeeded", "result": {"output": "Old result"}}}})
    assert not _has_completed_tool_evidence([read])
    new_result = ConversationActionReceipt(ConversationActionCall("save", "save_workspace_document", {}),
        {"status": "verified", "result": "New task result saved and verified"})
    assert _has_completed_tool_evidence([read, new_result])


def _automation_receipt(method, identifier="first", *, arguments=None, result=None):
    args = {"transport": "rest", "method": method,
            "path": "/api/config/automation/config/" + identifier,
            "body_json": "", "response_pointer": "", "offset": 0, "limit": 50}
    args.update(arguments or {})
    response = {"success": True, "truncated": False, "response_json": '{"alias":"Example"}',
                "total": 1, "next_offset": None, "external_state_verified": False}
    response.update(result or {})
    return ConversationActionReceipt(ConversationActionCall(method+":"+identifier,
        "home_assistant_request", args), {"status": "verified", "result": response})


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
def test_automation_write_requires_later_full_matching_readback(method):
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence as completed
    write, read = _automation_receipt(method), _automation_receipt("GET")
    assert not completed([write])
    assert not completed([read, write])
    assert not completed([write, _automation_receipt("GET", "other")])
    assert completed([write, read])
    assert not completed([write, read, write])
    assert completed([write, read, write, read])
    saved = ConversationActionReceipt(ConversationActionCall("save", "save_workspace_document", {}), {"status": "verified"})
    assert not completed([write, saved])


@pytest.mark.parametrize("arguments,result", [
    ({}, {"success": False}),
    ({}, {"truncated": True}),
    ({}, {"selection_error": "missing"}),
    ({"response_pointer": "/alias"}, {}),
    ({"offset": 1}, {}),
    ({}, {"next_offset": 1}),
    ({}, {"total": 2}),
    ({}, {"response_json": '"partial text"'}),
    ({}, {"response_json": "invalid"}),
    ({"path": "/api/config/automation/config/first?view=partial"}, {}),
])
def test_incomplete_automation_read_is_not_configuration_verification(arguments, result):
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence
    assert not _has_completed_tool_evidence([
        _automation_receipt("POST"), _automation_receipt("GET", arguments=arguments, result=result)])


def test_multiple_automation_targets_require_their_own_readbacks():
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence as completed
    writes = [_automation_receipt("POST"), _automation_receipt("POST", "second")]
    assert not completed([*writes, _automation_receipt("GET")])
    assert completed([*writes, _automation_receipt("GET"), _automation_receipt("GET", "second")])
    assert completed([_automation_receipt("POST", "%66irst"), _automation_receipt("GET")])
    # Other endpoint protocols and DELETE are outside this readback guarantee.
    assert completed([_automation_receipt("POST", arguments={"path": "/api/services/light/turn_on"})])
    assert completed([_automation_receipt("DELETE")])
    assert not completed([*writes, _automation_receipt("POST", arguments={"path": "/api/services/light/turn_on"})])


def _automation_batch(*, requested=None, rows=None, section="automation_configurations"):
    return ConversationActionReceipt(ConversationActionCall("batch", "read_home_assistant_inventory",
        {"section": section, "offset": 0, "automation_ids": requested or ["first"],
         "area_id": "", "snapshot_sha256": ""}),
        {"status": "verified", "inventory": {"automations": rows if rows is not None else [
            {"automation_id": "first", "configuration_read": True,
             "configuration_json": '{"alias":"Example"}', "coverage": {"complete": True}}]}})


def test_preferred_full_batch_readback_discharges_only_matching_writes():
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence as completed
    write, batch = _automation_receipt("POST"), _automation_batch()
    assert completed([write, batch])
    assert not completed([batch, write])
    assert not completed([write, batch, write])
    assert not completed([write, _automation_batch(section="automation_details")])
    assert not completed([write, _automation_batch(requested=["other"])])
    full = batch.output["inventory"]["automations"][0]
    partial = {"automation_id": "second", "configuration_read": False, "coverage": {"complete": False}}
    mixed = _automation_batch(requested=["first", "second"], rows=[full, partial])
    assert completed([write, mixed])
    assert not completed([write, _automation_receipt("POST", "second"), mixed])
    assert completed([_automation_receipt("POST", "%66irst"), batch])


@pytest.mark.parametrize("change", [
    {"automation_id": "other"}, {"configuration_read": False},
    {"coverage": {"complete": False}}, {"configuration_json": None},
    {"configuration_json": '"projection"'}, {"truncated": True},
])
def test_partial_or_wrong_batch_row_does_not_discharge_write(change):
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence
    row = _automation_batch().output["inventory"]["automations"][0]
    assert not _has_completed_tool_evidence([
        _automation_receipt("POST"), _automation_batch(rows=[{**row, **change}])])


@pytest.mark.parametrize("overrun_on_final", [True, False])
def test_budget_failure_keeps_only_a_returned_final_reply(overrun_on_final):
    _, spec, _, tools, journal, runner, _ = fixture()
    tools.release.set()
    class OverrunModel(Model):
        def generate(self, *args, **kwargs):
            from dataclasses import replace
            result = super().generate(*args, **kwargs)
            if (result.action_call is None) == overrun_on_final:
                return replace(result, usage=ConversationModelUsage.measured(
                    tool_calls=int(result.action_call is not None),
                    input_tokens=spec.grant.maximum_input_tokens + 1, output_tokens=10))
            return result
    runner.model = OverrunModel()
    repairs = []
    runner.failure_observer = lambda *args: repairs.append(type(args[-1]).__name__)
    outcome = asyncio.run(runner.run(spec, call_id="call:budget-report"))
    assert repairs == []
    assert outcome.status == "budget_exceeded" and outcome.result is None
    assert outcome.failure_report == ("The comparison was stored and read back."
                                      if overrun_on_final else None)
    assert len(journal.usages) == (3 if overrun_on_final else 1)
    assert len(tools.calls) == (2 if overrun_on_final else 0)
    assert outcome.usage.input_tokens > spec.grant.maximum_input_tokens


def test_local_input_budget_refusal_is_bounded_failure_without_new_model_or_tool():
    from eva.adapters.model.pydantic_conversation import _InputBudgetError
    _, spec, _, tools, journal, runner, _ = fixture()
    class RefusedModel:
        def generate(self, *args, **kwargs):
            raise _InputBudgetError("conversation request exceeds the runtime input budget")
    runner.model = RefusedModel()
    repairs = []
    runner.failure_observer = lambda *args: repairs.append(type(args[-1]).__name__)
    outcome = asyncio.run(runner.run(spec, call_id="call:input-budget"))
    assert repairs == []
    assert outcome.status == "budget_exceeded" and outcome.result is None
    assert outcome.failure_report.startswith("input_budget_exceeded:")
    assert outcome.error_fingerprint == hashlib.sha256(
        b"_InputBudgetError:conversation request exceeds the runtime input budget").hexdigest()
    assert tools.calls == [] and journal.usages == []
    assert outcome.retryable is False


def test_cancelled_final_reply_is_not_released_as_failure_report():
    _, spec, store, tools, _, runner, _ = fixture()
    tools.release.set()
    stopped = threading.Event()
    class CancelAtFinal(Model):
        def generate(self, *args, **kwargs):
            result = super().generate(*args, **kwargs)
            if result.action_call is None:
                store.stopped = True
                stopped.set()
            return result
    runner.model = CancelAtFinal()
    outcome = asyncio.run(runner.run(spec, call_id="call:cancel-report", cancellation_event=stopped))
    assert outcome.status == "cancelled" and outcome.result is None
    assert outcome.failure_report is None


def _budget_snapshot(context):
    import json
    item = next(value for value in context if value.startswith("Resterend budget van deze poging"))
    return json.JSONDecoder().raw_decode(item[item.index("{"):])[0]


def test_model_sees_updated_budget_without_extra_requests():
    _, spec, _, tools, journal, runner, _ = fixture()
    tools.release.set()
    snapshots = []
    class ObservingModel(Model):
        def generate(self, *args, **kwargs):
            snapshots.append(_budget_snapshot(kwargs["self_context"]))
            return super().generate(*args, **kwargs)
    runner.model = ObservingModel()
    outcome = asyncio.run(runner.run(spec, call_id="call:budget-guidance"))
    assert outcome.status == "succeeded"
    assert len(snapshots) == len(journal.usages) == 3
    assert snapshots[0]["measurement"] == "unmeasured"
    assert snapshots[0]["remaining"]["input_tokens"] is None
    for index in (1, 2):
        snapshot = snapshots[index]
        assert snapshot["used"]["model_runs"] == index
        assert snapshot["used"]["input_tokens"] == index * 30
        assert snapshot["used"]["output_tokens"] == index * 10
        assert snapshot["used"]["tool_calls"] == index
        assert snapshot["used"]["tool_dispatches"] == index
        assert snapshot["remaining"]["model_runs"] == spec.grant.maximum_model_runs - index
        assert snapshot["remaining"]["input_tokens"] == spec.grant.maximum_input_tokens - index * 30
        assert snapshot["remaining"]["tool_calls"] == spec.grant.maximum_tool_calls - index


def test_partial_measurement_does_not_invent_remaining_token_capacity():
    from eva.bootstrap.delegated_digital_runner import _remaining_budget_context
    _, spec, *_ = fixture()
    actual = ConversationModelUsage.partial(model_attempts=2, tool_calls=1, input_tokens=30, output_tokens=10)
    snapshot = _budget_snapshot((_remaining_budget_context(spec.grant, actual, calls=1, dispatches=3),))
    assert snapshot["used"]["input_tokens"] == 30
    assert snapshot["remaining"]["input_tokens"] is None
    assert snapshot["remaining"]["output_tokens"] is None
    assert snapshot["remaining"]["model_runs"] is None
    assert snapshot["remaining"]["tool_calls"] == max(0, spec.grant.maximum_tool_calls - 3)


def _budget_spec(profile, previous, *, grant=None, resumed=False):
    return profile.build_spec(source=previous.source.model_dump(mode="json"),
        source_ingress_sha256=previous.source_ingress_sha256, grant=grant,
        execution_id=previous.execution_id, work_id="work:resumed" if resumed else previous.work_id,
        episode_id=previous.episode_id, generation=2 if resumed else 1,
        parent_task_id=previous.work_id if resumed else previous.parent_task_id,
        owner_principal_id=previous.owner_principal_id, principal_binding_id=previous.principal_binding_id,
        task=previous.task, created_at=NOW, deadline=NOW+timedelta(seconds=300))


@pytest.mark.parametrize("legacy, expected", [(False, "succeeded"), (True, "budget_exceeded")])
def test_response_budget_is_not_reused_as_whole_task_budget(legacy, expected):
    from dataclasses import replace
    _, old, _, tools, _, runner, _ = fixture()
    runner.profile = replace(runner.profile, maximum_response_output_tokens=1200, maximum_output_tokens=9600)
    grant = runner.profile.grant()
    if legacy:
        grant = grant.model_copy(update={"maximum_output_tokens":1200,
                                        "maximum_total_tokens":grant.maximum_input_tokens+1200})
    spec = _budget_spec(runner.profile, old, grant=grant)
    class LargerOutput(Model):
        def generate(self, *args, **kwargs):
            result = super().generate(*args, **kwargs)
            return replace(result, usage=ConversationModelUsage.measured(
                tool_calls=int(result.action_call is not None), input_tokens=30, output_tokens=450))
    runner.model = LargerOutput()
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:output-budget"))
    assert outcome.status == expected, outcome
    assert outcome.usage.output_tokens == 1350
    assert len(tools.calls) == 2


@pytest.mark.parametrize("correct_input", [False, True])
def test_legacy_resume_keeps_receipts_and_new_release_without_budget_expansion(correct_input):
    from dataclasses import replace
    async def run():
        _, old, store, tools, _, runner, _ = fixture()
        legacy_profile = replace(runner.profile, maximum_output_tokens=1200)
        runner.profile = legacy_profile
        spec = _budget_spec(legacy_profile, old)
        saved = {}
        execute = tools.execute
        def persist(turn, call, *, step_index):
            receipt = execute(turn, call, step_index=step_index)
            saved[(background_execution_namespace(turn), step_index)] = receipt
            if step_index == 0: store.stopped = True
            return receipt
        tools.execute = persist
        tools.pending = lambda turn, step_index: saved.get((background_execution_namespace(turn), step_index))
        tools.release.set()
        assert (await runner.run(spec, call_id="call:old")).result is None
        store.stopped = False
        runner.profile = replace(legacy_profile, maximum_response_output_tokens=1200, maximum_output_tokens=9600,
            **({"maximum_response_input_tokens": legacy_profile.maximum_input_tokens,
                "maximum_input_tokens": legacy_profile.maximum_input_tokens * 8} if correct_input else {}))
        runner.journal_factory = lambda *_: Journal()
        resumed = _budget_spec(runner.profile, spec, grant=spec.grant, resumed=True)
        assert resumed.grant == spec.grant
        assert resumed.worker_profile_release_sha256 == runner.profile.release.worker_profile_release_sha256
        assert resumed.worker_profile_release_sha256 != spec.worker_profile_release_sha256
        result = await runner.run(resumed, call_id="call:new")
        assert result.status == "succeeded", result
        assert [call[2] for call in tools.calls] == [0, 1]
        assert result.usage.tool_calls == 1
    asyncio.run(run())


def test_cumulative_task_cap_still_stops_before_unverified_completion():
    from dataclasses import replace
    _, old, _, tools, _, runner, _ = fixture()
    runner.profile = replace(runner.profile, maximum_response_output_tokens=1200,
        maximum_completed_model_responses=2, maximum_output_tokens=2400)
    spec = _budget_spec(runner.profile, old)
    class LargerOutput(Model):
        def generate(self, *args, **kwargs):
            result = super().generate(*args, **kwargs)
            return replace(result, usage=ConversationModelUsage.measured(
                tool_calls=int(result.action_call is not None), input_tokens=30, output_tokens=900))
    runner.model = LargerOutput()
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:cumulative-cap"))
    assert outcome.status == "budget_exceeded", outcome
    assert outcome.result is None and outcome.usage.output_tokens == 2700


@pytest.mark.parametrize("prior_attempt, advance, expected_responses, expected_status", [
    (True, True, 3, "succeeded"),
    (False, True, 1, "incomplete_work"),
    (True, False, 2, "incomplete_work"),
])
def test_resume_reassesses_prior_blocker_but_current_or_unchanged_blocker_stops(
        monkeypatch, prior_attempt, advance, expected_responses, expected_status):
    import json
    import eva.bootstrap.delegated_digital_runner as module
    _, spec, _, tools, journal, runner, _ = fixture()
    spec = spec.model_copy(update={"work_id": "work:resume", "generation": 2,
                                  "parent_work_id": spec.work_id})
    progress = {"work_id": "work:one" if prior_attempt else spec.work_id,
                "revision": 1, "steps": [{"state": "blocked", "evidence": "Previous attempt tool budget exhausted"}]}
    monkeypatch.setattr(module, "load_work_progress", lambda *args: progress)
    tools.release.set()
    original_execute = tools.execute
    def execute(turn, call, *, step_index):
        receipt = original_execute(turn, call, step_index=step_index)
        progress.update(work_id=spec.work_id, revision=2, steps=[{"state": "done"}])
        return receipt
    tools.execute = execute
    class ResumeModel:
        responses = 0
        def generate(self, turn, identity, memory, recent_messages, **kwargs):
            self.responses += 1
            context = kwargs["self_context"]
            assert any(spec.work_id in line and "eerdere poging" in line for line in context)
            if self.responses == 1:
                budget_line = next(line for line in context if line.startswith("Resterend budget"))
                budget = json.JSONDecoder().raw_decode(budget_line[budget_line.index("{"):])[0]
                assert budget["used"]["tool_calls"] == 0
                assert budget["remaining"]["tool_calls"] == spec.grant.maximum_tool_calls
            call = (ConversationActionCall("resume-action", "use_connector_tool", {})
                    if self.responses == 2 and advance else None)
            return ConversationModelResult(None if call else "Saved blocker noted.", "controlled", call,
                usage=ConversationModelUsage.measured(tool_calls=int(call is not None), input_tokens=30, output_tokens=10))
    model = ResumeModel()
    runner.model = model
    outcome = asyncio.run(runner.run(spec, call_id="call:resume"))
    assert outcome.status == expected_status, outcome
    assert model.responses == expected_responses
    assert len(tools.calls) == int(prior_attempt and advance)
    assert len(journal.usages) == expected_responses


@pytest.mark.parametrize("failure", ["bounds", "pointer", "hash", "authority"])
def test_background_stored_selection_can_be_corrected_but_security_errors_stop(failure):
    import json
    from types import SimpleNamespace
    from eva.adapters.postgres.connector_results import ConnectorResults, result_capture
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
    from eva.application.background_execution import BackgroundExecutionScope, background_execution
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions
    from tests.connectors.test_connector_results import setup
    from tests.connectors.test_mcp_discovery import TURN
    adapter, command, provider_calls, initial = setup({"text": "Complete saved content " + "x" * 90000})
    dispatches = []
    with background_execution(BackgroundExecutionScope(TURN, "work:original", lambda turn: dispatches.append(turn))):
        capture = ConnectorResults(initial.timeline, TURN, lambda turn: None)
        with result_capture(capture):
            manifest = asyncio.run(adapter.execute(command)).details["invocation_response"]
        revoked = [False]
        def authorize(turn):
            if revoked[0]:
                raise ConversationConflict("owner authority revoked")
        route = PostgresExternalConversationTools(None,
            SimpleNamespace(action_names=("use_connector_tool",)),
            SimpleNamespace(supports_stored_results=True), authorize_turn=authorize)
        from contextlib import nullcontext
        route._execution_lock = lambda key: nullcontext()
        route._timeline = lambda turn: capture.timeline
        route._ensure_running = lambda turn: None
        route.pending = lambda turn, step_index=0: None
        actions = BackgroundConnectorActions((route,), ("use_connector_tool",), lambda turn: None, 6)
        class SelectionModel:
            responses = 0
            def generate(self, *args, **kwargs):
                self.responses += 1
                reader = manifest["reader"]["tool_id"]
                if self.responses == 1:
                    revoked[0] = failure == "authority"
                    if failure == "hash":
                        reader = reader[:-1] + ("a" if reader[-1] != "a" else "b")
                    selection = {"pointer": "/missing" if failure == "pointer" else "/text",
                                 "offset": 0, "limit": 8193 if failure == "bounds" else 100, "query": None}
                elif self.responses == 2:
                    assert "use_connector_tool" in kwargs["available_actions"]
                    assert kwargs["completed_action"].output["status"] == "selection_invalid"
                    selection = {"pointer": "/text", "offset": 0, "limit": 100, "query": None}
                else:
                    assert kwargs["completed_action"].output["result"]["text"].startswith("Complete saved content")
                    return ConversationModelResult("Saved content read.", "controlled")
                return ConversationModelResult(None, "controlled", ConversationActionCall(
                    "selection:" + str(self.responses), "use_connector_tool",
                    {"tool_id": reader, "arguments_json": json.dumps(selection)}))
        model = SelectionModel()
        conversation = LivingConversation(_Memory(), model, IdentityProfile("Eva", "Helpful", ("Be honest",)), actions)
        if failure in {"bounds", "pointer"}:
            reply = conversation.respond(TURN)
            assert reply.text == "Saved content read."
            assert model.responses == 3 and actions.calls == 2
            assert len(dispatches) == 2
            saved = [event for rows in capture.timeline.rows.values() for event in rows
                     if event.event_type == "CONNECTOR_SELECTION_READ"]
            assert len(saved) == 1
            data = saved[0].payload["data"]
            assert data["call_id"] == "selection:2"
            assert data["arguments"] == {"pointer": "/text", "offset": 0, "limit": 100, "query": None}
            assert data["output"]["sha256"] == manifest["sha256"]
            assert data["output"]["text"].startswith("Complete saved content")
            from eva.adapters.postgres.connector_results import _encoded
            assert data["output_sha256"] == hashlib.sha256(_encoded(data["output"])).hexdigest()
        else:
            with pytest.raises(ConversationConflict):
                conversation.respond(TURN)
            assert model.responses == 1
        assert len(provider_calls) == 1


@pytest.mark.parametrize("legacy, expected", [(False, "succeeded"), (True, "budget_exceeded")])
def test_multiple_responses_use_cumulative_input_without_expanding_legacy_grant(legacy, expected):
    from dataclasses import replace
    _, old, _, tools, _, runner, _ = fixture()
    runner.profile = replace(runner.profile, maximum_response_input_tokens=100,
                             maximum_input_tokens=800)
    grant = runner.profile.grant()
    if legacy:
        grant = grant.model_copy(update={"maximum_input_tokens": 100,
                                        "maximum_total_tokens": 100 + grant.maximum_output_tokens})
    spec = _budget_spec(runner.profile, old, grant=grant)
    snapshots = []
    class InputModel(Model):
        def generate(self, *args, **kwargs):
            snapshots.append(_budget_snapshot(kwargs["self_context"]))
            result = super().generate(*args, **kwargs)
            return replace(result, usage=ConversationModelUsage.measured(
                tool_calls=int(result.action_call is not None), input_tokens=45, output_tokens=10))
    runner.model = InputModel()
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:input-budget"))
    assert outcome.status == expected, outcome
    assert outcome.usage.input_tokens == 135
    assert len(tools.calls) == 2
    assert snapshots[-1]["limits"]["input_tokens_per_response"] == 100
    assert snapshots[-1]["limits"]["input_tokens"] == (100 if legacy else 800)


@pytest.mark.parametrize("historical", [False, True])
def test_configured_envelope_completes_learning_path_and_final_answer(monkeypatch, historical):
    """Exercise the real runner/loop across discovery, source, skill and result steps."""
    from dataclasses import replace
    from types import SimpleNamespace
    import eva.bootstrap.delegated_digital_runner as module
    from eva.bootstrap.delegated_digital_composition import build_digital_profile
    from tests.bootstrap.test_delegated_digital_composition import configuration

    settings, bundle = configuration()
    names = ("discover_connector_tools", "use_connector_tool", "save_workspace_document",
             "designate_reusable_procedure", "run_reusable_procedure")
    _, previous, _, _, journal, runner, _ = fixture()
    runner.profile = replace(build_digital_profile(settings, bundle), capability_ids=names)
    # The production profile includes optional progress/component tools; this
    # deterministic fixture replaces only their persistence, not the task loop.
    monkeypatch.setattr(module, "ComponentImprovementActions", lambda *args: SimpleNamespace(
        action_names=(), available_for=lambda turn: False, resolve_document_call=lambda call: call))
    calls = (
        ConversationActionCall("discover", names[0], {}),
        ConversationActionCall("documentation", names[1], {"operation": "documentation"}),
        ConversationActionCall("input", names[1], {"operation": "input"}),
        ConversationActionCall("save-method", names[2], {"document": "method"}),
        ConversationActionCall("register", names[3], {}),
        ConversationActionCall("execute", names[4], {}),
        ConversationActionCall("readback", names[1], {"operation": "readback"}),
        ConversationActionCall("save-result", names[2], {"document": "result"}),
    )
    state = {"calls": [], "documents": {}}

    class LearningTools:
        action_names = names
        def available_for(self, turn): return True
        def active_context(self, turn): return ()
        def pending(self, turn, *, step_index): return None
        def with_preparation_call_resolver(self, resolver): return self
        def execute(self, turn, call, *, step_index):
            from eva.application.background_execution import authorize_background_dispatch
            authorize_background_dispatch(turn)
            assert call == calls[step_index]
            state["calls"].append(call.call_id)
            if step_index == 1:
                state["documentation"] = "Return the sum of the supplied values."
            elif step_index == 2:
                state["input"] = [4, 7, 6]
            elif step_index == 3:
                state["documents"]["method"] = state["documentation"]
            elif step_index == 4:
                assert state["documents"]["method"]
                return ConversationActionReceipt(call, {"contract": "ProcedureReferenceAction/v1",
                    "status": "designated", "reference": "procedure:controlled"})
            elif step_index == 5:
                state["result"] = sum(state["input"])
                return ConversationActionReceipt(call, {"contract": "ProcedureReferenceAction/v1",
                    "status": "execution_completed", "output": state["result"]})
            elif step_index == 6:
                assert state["result"] == 17
                state["verified"] = True
            elif step_index == 7:
                assert state["verified"]
                state["documents"]["result"] = state["result"]
            return ConversationActionReceipt(call, {"status": "verified"})

    class LearningModel:
        responses = 0
        def generate(self, *args, **kwargs):
            index = self.responses
            self.responses += 1
            call = calls[index] if index < len(calls) else None
            if call is None:
                assert state["documents"]["result"] == 17
            return ConversationModelResult(None if call else "Saved verified result: 17.", "controlled", call,
                usage=ConversationModelUsage.measured(tool_calls=int(call is not None),
                    input_tokens=100, output_tokens=20))

    grant = None
    if historical:
        grant = next(g for g in runner.profile.historical_grants
                     if g.maximum_model_runs == 8 and g.maximum_tool_calls == 6).model_copy(update={"capability_ids": list(names)})
    spec = _budget_spec(runner.profile, previous, grant=grant)
    runner.model, runner.connector_tools = LearningModel(), (LearningTools(),)
    outcome = asyncio.run(runner.run(spec, call_id="call:complete-path"))
    if historical:
        assert outcome.status == "budget_exceeded", outcome
        assert spec.grant.maximum_model_runs == 8 and spec.grant.maximum_tool_calls == 6
        assert len(state["calls"]) == 6
        assert "result" not in state["documents"] and outcome.result is None
    else:
        assert outcome.status == "succeeded", outcome
        assert state["documents"]["result"] == 17
        assert outcome.result.output == "Saved verified result: 17."
        assert len(state["calls"]) == outcome.usage.tool_calls == 8
        assert len(journal.usages) == outcome.usage.completed_model_responses == 9
        _validate_usage(spec, outcome.usage, successful=True)


@pytest.mark.parametrize("variant", [0, 1, 2])
def test_new_envelope_resumes_exact_old_grant_without_replaying_completed_effect(variant):
    from dataclasses import replace
    from eva.bootstrap.delegated_digital_composition import build_digital_profile
    from tests.bootstrap.test_delegated_digital_composition import configuration

    source, previous, store, tools, _, runner, _ = fixture()
    settings, bundle = configuration()
    current = replace(build_digital_profile(settings, bundle), capability_ids=Tools.action_names)
    legacy = tuple(g for g in current.historical_grants
                   if g.maximum_model_runs == 8 and g.maximum_tool_calls == 6)
    grant = legacy[variant].model_copy(update={"capability_ids": list(Tools.action_names)})
    old_profile = replace(runner.profile, maximum_input_tokens=grant.maximum_input_tokens,
        maximum_output_tokens=grant.maximum_output_tokens)
    old = _budget_spec(old_profile, previous, grant=grant)
    runner.profile = old_profile
    saved = {}
    execute = tools.execute
    def persist(turn, call, *, step_index):
        receipt = execute(turn, call, step_index=step_index)
        saved[(background_execution_namespace(turn), step_index)] = receipt
        if step_index == 0: store.stopped = True
        return receipt
    tools.execute = persist
    tools.pending = lambda turn, step_index: saved.get((background_execution_namespace(turn), step_index))
    tools.release.set()
    assert asyncio.run(runner.run(old, call_id="call:old-envelope")).result is None
    store.stopped = False
    runner.profile = current
    runner.journal_factory = lambda *_: Journal()
    resumed = _budget_spec(current, old, grant=old.grant, resumed=True)
    assert resumed.grant.to_payload() == old.grant.to_payload()
    assert resumed.execution_id == old.execution_id
    assert resumed.worker_profile_release_sha256 != old.worker_profile_release_sha256
    outcome = asyncio.run(runner.run(resumed, call_id="call:resumed-envelope"))
    assert outcome.status == "succeeded", outcome
    assert [call[2] for call in tools.calls] == [0, 1]
    assert outcome.usage.tool_calls == 1



def test_runtime_allowance_usage_survives_final_result_and_workboard_serialization():
    from dataclasses import replace
    from eva.bootstrap.delegated_digital_composition import build_digital_profile
    from eva.contracts.workboard import WorkBoardUsage
    from tests.bootstrap.test_delegated_digital_composition import configuration
    _, previous, _, tools, _, runner, _ = fixture()
    settings, bundle = configuration()
    settings.runtime_resource_budget = replace(settings.runtime_resource_budget, max_input_tokens=65536)
    runner.profile = replace(build_digital_profile(settings, bundle), capability_ids=Tools.action_names)
    spec = _budget_spec(runner.profile, previous)
    class ModelAtDeclaredLimits:
        responses = 0
        def generate(self, *args, **kwargs):
            self.responses += 1
            call = (ConversationActionCall("action:" + str(self.responses), "use_connector_tool", {})
                    if self.responses < 32 else None)
            return ConversationModelResult(None if call else "Verified task result.", "controlled", call,
                usage=ConversationModelUsage.measured(tool_calls=int(call is not None),
                    input_tokens=65536, output_tokens=1200))
    runner.model = ModelAtDeclaredLimits()
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:configured-allowance"))
    assert outcome.status == "succeeded", outcome
    assert outcome.usage.completed_model_responses == 32 and outcome.usage.tool_calls == 31
    assert outcome.usage.input_tokens == 2097152
    assert outcome.usage.output_tokens == 38400
    _validate_usage(spec, outcome.usage, successful=True)
    usage = WorkBoardUsage(contract="EvaWorkBoardUsage/v1", schema_version=1,
        **{name: getattr(outcome.usage, name) for name in ("measurement", "input_tokens",
            "output_tokens", "total_tokens", "cost_usd_micros")})
    assert WorkBoardUsage.model_validate(usage.model_dump(mode="json")).total_tokens == 2135552


@pytest.mark.parametrize("typed, cancelled, expected", [
    (True, False, "timed_out"),
    (True, True, "cancelled"),
    (False, False, "internal_error"),
])
def test_model_deadline_keeps_usage_and_prior_effect_without_retry(typed, cancelled, expected):
    from eva.adapters.model.contracts import ConversationModelDeadlineExceeded, ConversationModelError
    _, spec, _, tools, journal, runner, _ = fixture()
    cancellation = threading.Event()
    grant_before = spec.grant.to_payload()
    error_type = ConversationModelDeadlineExceeded if typed else ConversationModelError
    class DeadlineAfterEffect(Model):
        requests = 0
        def generate(self, *args, **kwargs):
            self.requests += 1
            if kwargs.get("completed_action") is not None:
                if cancelled:
                    cancellation.set()
                raise error_type("conversation provider deadline exceeded")
            return super().generate(*args, **kwargs)
    model = DeadlineAfterEffect()
    runner.model = model
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:model-deadline",
                                    cancellation_event=cancellation))
    assert runner.clock() == NOW  # The overall admitted task still has time.
    assert outcome.status == expected and outcome.result is None
    assert outcome.failure_report is None
    assert model.requests == 2 and len(tools.calls) == 1
    assert len(journal.usages) == outcome.usage.completed_model_responses == 1
    assert outcome.usage.tool_calls == 1
    assert outcome.usage.input_tokens == 30 and outcome.usage.output_tokens == 10
    assert outcome.error_fingerprint == hashlib.sha256(
        (error_type.__name__ + ":conversation provider deadline exceeded").encode()).hexdigest()
    assert spec.grant.to_payload() == grant_before


@pytest.mark.parametrize("legacy, prior_output, expected", [
    (False, 0, "succeeded"), (True, 0, "internal_error"), (False, 37_200, "internal_error")])
def test_real_adapter_uses_remaining_task_output_for_longer_tool_request(tmp_path, legacy, prior_output, expected):
    from dataclasses import replace
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from eva.application.conversation import ConversationToolDescriptor
    from tests.model.test_pydantic_conversation_model import _runtime_budget, _TaskOutputUsageModel
    from tests.support.scripted_pydantic_conversation import ScriptedPydanticConversation, ScriptedPhase, ScriptedCall
    _, old, _, tools, _, runner, _ = fixture()
    runner.profile = replace(runner.profile, maximum_response_output_tokens=1_200,
        maximum_response_input_tokens=65_536, maximum_input_tokens=2_097_152,
        maximum_output_tokens=38_400, maximum_model_runs=32,
        maximum_completed_model_responses=32, maximum_tool_calls=31)
    grant = runner.profile.grant()
    if legacy:
        grant = runner.profile.compatible_grants()[-1]
    spec = _budget_spec(runner.profile, old, grant=grant)
    scripted = ScriptedPydanticConversation((
        ScriptedPhase.deferred(ScriptedCall("discover", "discover_connector_tools", {})),
        ScriptedPhase.deferred(ScriptedCall("perform", "use_connector_tool", {})),
        ScriptedPhase.text("The comparison was stored and read back.")))
    scripted.model = _TaskOutputUsageModel(scripted.model, (82, 1_634, 63))
    class DurableJournal(Journal):
        def complete_model_request(self, turn, request, usage, **kwargs): self.usages.append(usage)
    journal = DurableJournal()
    if prior_output:
        journal.usages.append(ConversationModelUsage.measured(
            model_attempts=1, tool_calls=0, input_tokens=100, output_tokens=prior_output))
    runner.journal_factory = lambda *_: journal
    runner.model = PydanticConversationModel(auth_file=tmp_path/"unused.json", model_backend=scripted.model,
        resource_budget=_runtime_budget(max_input_tokens=65_536), conversation_tools=tuple(
            ConversationToolDescriptor(name, "Controlled task tool", {"type":"object", "properties":{}, "required":[], "additionalProperties":False})
            for name in tools.action_names))
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:long-output"))
    assert outcome.status == expected, outcome
    assert [call[2] for call in tools.calls] == ([0, 1] if expected == "succeeded" else [0])
    assert len(scripted.captures) == (3 if expected == "succeeded" else 2)
    assert spec.grant == grant
    if expected == "succeeded":
        assert outcome.result is not None and 1_779 <= outcome.usage.output_tokens < grant.maximum_output_tokens
        assert runner.model._resource_budget.max_output_tokens == 1_200


@pytest.mark.parametrize("prior", ["exhausted", "unknown"])
def test_background_unknown_or_exhausted_usage_stops_before_new_admission(tmp_path, prior):
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from tests.model.test_pydantic_conversation_model import _runtime_budget
    from tests.support.scripted_pydantic_conversation import ScriptedPydanticConversation, ScriptedPhase
    _, spec, _, tools, journal, runner, _ = fixture()
    # Production journals convert an unknown admitted request to partial zeros.
    journal.usages.append((ConversationModelUsage.partial if prior == "unknown" else ConversationModelUsage.measured)(
        model_attempts=1, tool_calls=0, input_tokens=0,
        output_tokens=0 if prior == "unknown" else spec.grant.maximum_output_tokens))
    admissions = []
    journal.begin_model_request = lambda turn: admissions.append(turn)
    scripted = ScriptedPydanticConversation((ScriptedPhase.text("No call allowed."),))
    runner.model = PydanticConversationModel(auth_file=tmp_path/"unused.json", model_backend=scripted.model,
        resource_budget=_runtime_budget(max_input_tokens=65_536))
    # No offered descriptors are needed to establish the pre-admission bound.
    tools.available_for = lambda turn: False
    outcome = asyncio.run(runner.run(spec, call_id="call:blocked-output"))
    assert outcome.status == ("invalid_usage" if prior == "unknown" else "budget_exceeded"), outcome
    assert admissions == scripted.captures == tools.calls == []



@pytest.mark.parametrize("prior_effect", [False, True])
def test_unknown_usage_after_unavailable_failure_cannot_start_internal_retry(tmp_path, prior_effect):
    from eva.adapters.model.openai_codex_provider import CodexProviderError
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from tests.model.test_pydantic_conversation_model import _runtime_budget
    from tests.support.scripted_pydantic_conversation import ScriptedPydanticConversation, ScriptedPhase, ScriptedCall
    from eva.application.conversation import ConversationToolDescriptor
    _, spec, _, tools, _, runner, _ = fixture()
    admissions = []
    class DurableJournal(Journal):
        def begin_model_request(self, turn):
            admissions.append(turn)
            return str(len(admissions))
        def complete_model_request(self, turn, request, usage, **kwargs): self.usages.append(usage)
        def model_usage(self, turn):
            return ConversationModelUsage.aggregate(tuple(
                ConversationModelUsage.partial(model_attempts=1, tool_calls=0, input_tokens=0, output_tokens=0)
                if usage.measurement == "unmeasured" else usage for usage in self.usages))
    journal = DurableJournal()
    repair_calls = []
    runner.failure_observer = lambda *args: repair_calls.append(args)
    runner.journal_factory = lambda *_: journal
    phases = ([ScriptedPhase.deferred(ScriptedCall("read-once", "use_connector_tool", {}))]
              if prior_effect else [])
    scripted = ScriptedPydanticConversation((*phases,
        ScriptedPhase.failure(CodexProviderError("unavailable")),
        ScriptedPhase.text("Retry must not start.")))
    runner.model = PydanticConversationModel(auth_file=tmp_path/"unused.json", model_backend=scripted.model,
        resource_budget=_runtime_budget(max_input_tokens=65_536), conversation_tools=tuple(
            ConversationToolDescriptor(name, "Controlled task tool", {
                "type":"object", "properties":{}, "required":[], "additionalProperties":False})
            for name in tools.action_names) if prior_effect else ())
    tools.available_for = lambda turn: prior_effect
    tools.release.set()
    grant_before = spec.grant.to_payload()
    outcome = asyncio.run(runner.run(spec, call_id="call:unknown-retry"))
    assert outcome.status == "provider_unavailable", outcome
    assert len(admissions) == len(scripted.captures) == (2 if prior_effect else 1)
    assert len(tools.calls) == int(prior_effect)
    assert journal.usages[-1] == ConversationModelUsage.unmeasured()
    if prior_effect:
        assert journal.usages[0].measurement == "measured"
        assert outcome.usage.input_tokens == journal.usages[0].input_tokens
        assert outcome.usage.output_tokens == journal.usages[0].output_tokens
    assert outcome.usage.measurement == "partial" and outcome.retryable is False
    assert spec.grant.to_payload() == grant_before
    assert repair_calls == [] and outcome.failure_report is None


@pytest.mark.parametrize("boundary", ["task_deadline", "shorter_deadline", "legacy_grant", "owner_stop", "expired_before_admission"])
def test_task_boundary_closes_blocked_provider_with_longer_phase_limit(tmp_path, monkeypatch, boundary):
    """Exercise runner watcher through the real provider transport without networking."""
    from dataclasses import replace
    import httpx2
    from eva.adapters.model.openai_codex_provider import OpenAICodexProvider
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from tests.model.test_pydantic_conversation_model import _runtime_budget
    _, original, _, tools, _, runner, _ = fixture()
    grant = runner.profile.grant()
    if boundary == "legacy_grant":
        grant = replace(runner.profile, timeout_seconds=30).grant()
        runner.profile = replace(runner.profile, historical_grants=(grant,))
    spec = _budget_spec(runner.profile, original, grant=grant)
    if boundary == "shorter_deadline":
        spec = spec.model_copy(update={"deadline": (NOW + timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%SZ")})
    grant_before = spec.grant.to_payload()
    clock = [NOW + timedelta(seconds=301) if boundary == "expired_before_admission" else NOW]
    runner.clock = lambda: clock[0]
    started, closed, owner_stop = threading.Event(), threading.Event(), threading.Event()
    requests, admissions, provider_limits, sessions = [], [], [], []
    class BlockedStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.Event().wait()
            yield b"unreachable"
        async def aclose(self): closed.set()
    async def respond(request):
        requests.append(request)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               stream=BlockedStream(), request=request)
    class LocalProvider(OpenAICodexProvider):
        def __init__(self, settings, *, credential_loader):
            provider_limits.append(settings.timeout_seconds)
            super().__init__(settings, credential_loader=lambda: ("test", "test"),
                             network_transport=httpx2.MockTransport(respond))
        async def __aenter__(self):
            session = await super().__aenter__()
            sessions.append(session)
            return session
    class DurableJournal(Journal):
        def begin_model_request(self, turn):
            admissions.append(turn)
            return str(len(admissions))
        def complete_model_request(self, turn, request, usage, **kwargs): self.usages.append(usage)
    monkeypatch.setattr("eva.adapters.model.pydantic_conversation.OpenAICodexProvider", LocalProvider)
    journal = DurableJournal()
    runner.journal_factory = lambda *_: journal
    runner.model = PydanticConversationModel(auth_file=tmp_path / "unused.json", timeout_seconds=120,
        resource_budget=_runtime_budget(max_input_tokens=65_536))
    tools.available_for = lambda turn: False
    async def run():
        task = asyncio.create_task(runner.run(spec, call_id="call:phase-boundary", cancellation_event=owner_stop))
        if boundary != "expired_before_admission":
            assert await asyncio.to_thread(started.wait, 3)
            if boundary == "owner_stop":
                owner_stop.set()
            else:
                clock[0] = NOW + timedelta(seconds={"task_deadline":301, "shorter_deadline":21, "legacy_grant":31}[boundary])
        outcome = await asyncio.wait_for(task, 3)
        assert outcome.status == ("cancelled" if boundary == "owner_stop" else "timed_out"), outcome
        assert outcome.result is None
    asyncio.run(run())
    expected_calls = 0 if boundary == "expired_before_admission" else 1
    assert len(requests) == len(admissions) == len(journal.usages) == expected_calls
    expected_limit = {"shorter_deadline": 20, "legacy_grant": 30}.get(boundary, 300)
    assert len(provider_limits) == expected_calls
    assert all(expected_limit - 0.2 <= limit <= expected_limit for limit in provider_limits)
    assert tools.calls == [] and spec.grant.to_payload() == grant_before
    if expected_calls:
        assert closed.is_set() and sessions[0].local_stream_closed is True

def test_background_research_uses_single_request_context():
    from eva.application.background_execution import BackgroundExecutionScope, background_execution
    from eva.adapters.model.pydantic_conversation import _native_research_context
    source = ConversationTurn.private("tenant", "install", "owner", "chat", "message",
        "Research", "2026-09-28T19:00:00Z")
    assert not _native_research_context()
    with background_execution(BackgroundExecutionScope(source, "work:research")):
        assert _native_research_context()
    assert not _native_research_context()


def test_each_model_turn_observes_remaining_admitted_wall_time():
    """Time spent in prior model/tool phases is deducted, without extending the grant."""
    import json
    _, spec, _, tools, _, runner, _ = fixture()
    # The host's admitted deadline may be shorter than the ordinary grant.
    spec = spec.model_copy(update={"deadline": (NOW + timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%SZ")})
    current = [NOW]
    runner.clock = lambda: current[0]
    observed = []
    base = Model()
    class ClockAwareModel:
        def generate(self, *args, **kwargs):
            context = next(value for value in kwargs["self_context"] if "remaining" in value and "wall_seconds" in value)
            budget = json.JSONDecoder().raw_decode(context[context.index("{"):])[0]
            from eva.application.background_execution import background_model_time_limit
            observed.append((budget["remaining"]["wall_seconds"], background_model_time_limit(args[0])))
            result = base.generate(*args, **kwargs)
            current[0] += timedelta(seconds=30)
            return result
    runner.model = ClockAwareModel()
    tools.release.set()
    result = asyncio.run(runner.run(spec, call_id="call:wall-budget"))
    assert result.status == "succeeded", result
    assert observed == [(180, 180), (150, 150), (120, 120)]
    assert len(tools.calls) == 2


@pytest.mark.parametrize("verified_observation", [True, False])
@pytest.mark.parametrize("later_failure", ["none", "ha", "read"])
def test_blocked_plan_keeps_returned_findings_only_after_verified_work(monkeypatch, verified_observation, later_failure):
    """A blocked investigation retains its explanation, never a successful result."""
    from types import SimpleNamespace
    import eva.bootstrap.delegated_digital_runner as module
    import eva.adapters.postgres.work_corrections as corrections
    _, spec, _, _, _, runner, _ = fixture()
    monkeypatch.setattr(module, "BackgroundWorkProgress", lambda *a: SimpleNamespace(action_names=()))
    monkeypatch.setattr(module, "ComponentImprovementActions", lambda *a: SimpleNamespace(action_names=()))
    monkeypatch.setattr(module, "load_work_progress", lambda *a: {
        "work_id": spec.work_id, "steps": [{"state": "blocked"}]})
    monkeypatch.setattr(corrections, "work_corrections", lambda *a: ())
    class ControlledConversation:
        def __init__(self, memory, model, identity, actions): self.actions = actions
        def respond(self, turn, **kwargs):
            if verified_observation:
                self.actions.receipts.append(ConversationActionReceipt(
                    ConversationActionCall("read", "read_home_assistant_inventory", {}),
                    {"status": "verified"}))
            if later_failure == "ha":
                self.actions.receipts.append(ConversationActionReceipt(
                    ConversationActionCall("unavailable", "home_assistant_request", {}),
                    {"status": "verified", "result": {"success": False}}))
            elif later_failure == "read":
                self.actions.receipts.append(ConversationActionReceipt(
                    ConversationActionCall("unavailable", "use_connector_tool", {}),
                    {"status": "failed", "recoverable_read_error": True,
                     "proof": {"evidence": {"source": "mcp_gateway_read_error", "operation_kind": "read"}}}))
            return SimpleNamespace(text="Observed provider error. Further access is unavailable.")
    monkeypatch.setattr(module, "LivingConversation", ControlledConversation)
    outcome = asyncio.run(runner.run(spec, call_id="call:blocked-report"))
    assert outcome.status == "incomplete_work" and outcome.result is None
    assert outcome.retryable is False
    assert outcome.failure_report == ("Observed provider error. Further access is unavailable."
        if verified_observation else "Niet afgerond; geen gecontroleerd taakresultaat. "
        "Onbevestigde verklaring van de uitvoerder: Observed provider error. Further access is unavailable.")


def test_programming_launch_without_terminal_process_state_is_not_completed(monkeypatch):
    import eva.bootstrap.delegated_digital_runner as module
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    closed = []
    class PendingProgramming:
        action_names = ()
        def __init__(self, *args): pass
        def available_for(self, turn): return False
        def verify_idle(self): return False
        def close(self): closed.append(True)
    monkeypatch.setattr(module, "ProgrammingActions", PendingProgramming)
    outcome = asyncio.run(runner.run(spec, call_id="call:pending-program"))
    assert outcome.status == "incomplete_work" and outcome.result is None
    assert closed == [True]


def test_programming_launch_receipt_alone_is_not_completed_work():
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence
    receipt = ConversationActionReceipt(ConversationActionCall("launch", "use_programming_tool", {
        "tool_name": "start_process", "arguments_json": '{"command":"python -V"}'}),
        {"status": "verified", "programming_result": {"isError": False}})
    assert _has_completed_tool_evidence([receipt]) is False


@pytest.mark.parametrize("name,arguments", [
    ("start_programming_process", {"command": "python -V", "timeout_ms": 1000}),
    ("use_programming_tool", {"tool_name": "start_process", "arguments_json": '{"command":"python -V","timeout_ms":1000}'}),
])
def test_typed_and_legacy_process_start_do_not_prove_completion(name, arguments):
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence
    receipt = ConversationActionReceipt(ConversationActionCall("launch", name, arguments),
        {"status": "verified", "programming_result": {"isError": False}})
    assert not _has_completed_tool_evidence([receipt])


@pytest.mark.parametrize("is_error", [True, False])
def test_typed_file_write_obeys_upstream_error_result(is_error):
    from eva.bootstrap.delegated_digital_runner import _has_completed_tool_evidence
    receipt = ConversationActionReceipt(ConversationActionCall("write", "write_programming_file", {
        "path": "/workspace/main.py", "content": "print(42)", "mode": "rewrite"}),
        {"status": "verified", "programming_result": {"isError": is_error}})
    assert _has_completed_tool_evidence([receipt]) is (not is_error)


@pytest.mark.parametrize("instructions,expected", [
    (("Use three points.", "Use three points."), ("Use three points.",)),
    (("Use three points.", "Use a paragraph.", "Use three points."),
     ("Use a paragraph.", "Use three points.")),
    (("Use three points.", "Use three points!"),
     ("Use three points.", "Use three points!")),
])
def test_task_model_keeps_distinct_corrections_in_last_occurrence_order(instructions, expected):
    """Repeated resumes must not expand input or reverse the latest correction."""
    from copy import deepcopy
    from eva.bootstrap.delegated_digital_runner import _TaskModel

    class Capture:
        def generate(self, *args, self_context=(), **kwargs):
            return self_context

    corrections = tuple({"instruction": text, "work_id": f"work:{index}"}
                        for index, text in enumerate(instructions))
    original = deepcopy(corrections)
    model = _TaskModel(Capture(), "Write the requested result.", corrections=corrections)
    prefix = "Bewaarde bijsturing van de eigenaar, in volgorde; latere correcties vervangen eerdere alleen waar ze botsen: "
    context = model.generate(self_context=("Current task state.",))
    assert tuple(text.removeprefix(prefix) for text in context if text.startswith(prefix)) == expected
    assert context[0] == "Current task state."
    assert corrections == original


def test_followup_worker_recalls_bound_task_and_latest_feedback_before_model(monkeypatch):
    """A vague original message must not hide the topic and owner's correction."""
    from dataclasses import replace
    import eva.adapters.postgres.work_corrections as corrections

    source, spec, store, tools, journal, runner, identity = fixture()
    source = replace(source, text="Doe het nog eens.")
    spec = spec.model_copy(update={
        "task": "Compare the documents and save a short household agenda summary.",
        "source_ingress_sha256": canonical_sha256(PostgresConversationJournal._ingress_data(source)),
    })
    runner.source_loader = lambda _: source
    feedback = "De vorige samenvatting was te technisch. Gebruik voortaan drie korte actiepunten."
    monkeypatch.setattr(corrections, "work_corrections", lambda *args: (
        {"instruction": feedback, "recorded_at": source.occurred_at, "work_id": spec.work_id},
    ))

    class RelevantMemory(_Memory):
        def __init__(self):
            self.queries = []
        def recall_for_presence(self, query):
            self.queries.append(query)
            return super().recall_for_presence(query)

    memory = RelevantMemory()
    runner.memory = memory
    tools.release.set()
    outcome = asyncio.run(runner.run(spec, call_id="call:followup"))
    assert outcome.status == "succeeded", outcome
    assert len(memory.queries) == 1
    assert "household agenda summary" in memory.queries[0].query_text
    assert feedback in memory.queries[0].query_text
    assert memory.queries[0].principal_id == source.principal_id
    assert memory.queries[0].audience == source.audience
    assert all(call[0] == source for call in tools.calls)
    assert source.text == "Doe het nog eens."
    assert outcome.usage.completed_model_responses == 3
    assert outcome.usage.tool_calls == 2


@pytest.mark.parametrize("fast", [False, True])
def test_bound_task_memory_keeps_existing_backend_path_and_query_scope(fast):
    from dataclasses import asdict
    from eva.application.memory import RecallCurrentFacts
    from eva.bootstrap.delegated_digital_runner import _TaskMemory

    source = ConversationTurn.private("tenant", "install", "owner", "chat", "message",
                                      "Doe het nog eens.", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    query = RecallCurrentFacts("recall", "install", "tenant", "owner", source.audience,
        "chat", None, "conversation_reply", source.occurred_at,
        {"kind": "person", "principal_id": "owner"}, ("owner",), source.text,
        maximum_facts=7, allowed_privacy_classes=("confidential",))
    calls = []
    class Backend:
        def recall_for_presence(self, actual):
            calls.append(("normal", actual))
            return "normal-result"
        def recall_for_presence_fast(self, actual):
            calls.append(("fast", actual))
            return "fast-result"
    memory = _TaskMemory(Backend(), source, "Maak een agendaoverzicht.", (
        {"instruction": "Beperk het tot drie actiepunten."},))
    method = memory.recall_for_presence_fast if fast else memory.recall_for_presence
    assert method(query) == ("fast-result" if fast else "normal-result")
    assert len(calls) == 1 and calls[0][0] == ("fast" if fast else "normal")
    original, actual = asdict(query), asdict(calls[0][1])
    assert actual.pop("query_text").endswith("Beperk het tot drie actiepunten.")
    original.pop("query_text")
    assert actual == original


@pytest.mark.parametrize("change", [
    {"tenant_id": "other"}, {"installation_id": "other"},
    {"conversation_id": "other"}, {"project_id": "other"},
    {"subject_ids": ("other",)}, {"scope": {"kind": "person", "principal_id": "other"}},
    {"query_purpose": "initiative"},
])
def test_bound_task_memory_never_sends_private_context_under_another_query(change):
    from dataclasses import replace
    from eva.application.memory import RecallCurrentFacts
    from eva.bootstrap.delegated_digital_runner import _TaskMemory

    source = ConversationTurn.private("tenant", "install", "owner", "chat", "message",
                                      "Doe het nog eens.", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    query = RecallCurrentFacts("recall", "install", "tenant", "owner", source.audience,
        "chat", None, "conversation_reply", source.occurred_at,
        {"kind": "person", "principal_id": "owner"}, ("owner",), source.text)
    class NoDispatch:
        def recall_for_presence(self, actual):
            raise AssertionError("wrong scope reached memory transport")
        recall_for_presence_fast = recall_for_presence
    memory = _TaskMemory(NoDispatch(), source, "Privéopdracht.", ())
    with pytest.raises(ConversationConflict, match="background memory query differs"):
        memory.recall_for_presence_fast(replace(query, **change))


@pytest.mark.parametrize("use_feedback", [True, False])
def test_no_plan_no_evidence_gets_one_bounded_completion_feedback(use_feedback):
    _, spec, _, tools, journal, runner, _ = fixture()
    tools.release.set()
    class PrematureFinish(Model):
        responses = 0
        def generate(self, *args, **kwargs):
            self.responses += 1
            feedback = any("geen gecontroleerde taakresultaten" in item
                           for item in kwargs["self_context"])
            if not feedback or not use_feedback:
                return ConversationModelResult("No current source has been checked.", "controlled",
                    usage=ConversationModelUsage.measured(input_tokens=30, output_tokens=10, tool_calls=0))
            return super().generate(*args, **kwargs)
    model = PrematureFinish()
    runner.model = model
    outcome = asyncio.run(runner.run(spec, call_id="call:missing-completion"))
    if use_feedback:
        assert outcome.status == "succeeded" and outcome.result is not None
        assert [c[1] for c in tools.calls] == ["discover_connector_tools", "use_connector_tool"]
        assert model.responses == 4 and outcome.usage.tool_calls == 2
    else:
        assert outcome.status == "incomplete_work" and outcome.result is None
        assert model.responses == 2 and not tools.calls
        assert outcome.failure_report == ("Niet afgerond; geen gecontroleerd taakresultaat. "
            "Onbevestigde verklaring van de uitvoerder: No current source has been checked.")
    assert len(journal.usages) == model.responses
    _validate_usage(spec, outcome.usage, successful=use_feedback)


@pytest.mark.parametrize("prior_effect", [False, True])
def test_recorded_blocker_preserves_open_work_without_code_repair(monkeypatch, prior_effect):
    import copy
    import eva.bootstrap.delegated_digital_runner as module

    source, spec, store, tools, journal, runner, identity = fixture()
    progress = {"work_id": spec.work_id, "revision": 1,
                "steps": [{"id": "read-source", "state": "blocked",
                           "evidence": "Account login must be completed by its owner."}],
                "handoff": "Open the existing account portal and complete its login."}
    preserved = copy.deepcopy(progress)
    monkeypatch.setattr(module, "load_work_progress", lambda *args: progress)
    repair_calls = []
    runner.failure_observer = lambda *args: repair_calls.append(args)
    tools.release.set()

    class BlockedAccount:
        def generate(self, *args, **kwargs):
            call = (ConversationActionCall("inspect-once", "use_connector_tool", {})
                    if prior_effect and kwargs.get("completed_action") is None else None)
            return ConversationModelResult(
                None if call else "The account requires its owner's login; the work remains open.",
                "controlled", call, usage=ConversationModelUsage.measured(
                    input_tokens=30, output_tokens=10, tool_calls=int(call is not None)))

    runner.model = BlockedAccount()
    grant_before = spec.grant.to_payload()
    outcome = asyncio.run(runner.run(spec, call_id="call:blocked-account"))
    assert outcome.status == "incomplete_work" and outcome.result is None
    assert outcome.retryable is False and repair_calls == []
    assert outcome.usage.completed_model_responses == (2 if prior_effect else 1)
    assert outcome.usage.tool_calls == len(tools.calls) == int(prior_effect)
    assert "owner's login" in outcome.failure_report
    assert progress == preserved and spec.grant.to_payload() == grant_before
    assert outcome.error_fingerprint is not None


@pytest.mark.parametrize("fault", ["internal", "unfinished_without_blocker"])
def test_actual_faults_still_reach_existing_code_repair_observer(monkeypatch, fault):
    import eva.bootstrap.delegated_digital_runner as module

    source, spec, store, tools, journal, runner, identity = fixture()
    if fault == "unfinished_without_blocker":
        monkeypatch.setattr(module, "load_work_progress", lambda *args: {
            "work_id": spec.work_id, "revision": 1,
            "steps": [{"id": "unfinished", "state": "pending", "evidence": "Not executed yet"}],
        })
    repair_calls = []
    runner.failure_observer = lambda *args: repair_calls.append(args)

    class FaultyTask:
        def generate(self, *args, **kwargs):
            if fault == "internal":
                raise RuntimeError("Controlled internal implementation failure")
            return ConversationModelResult("No progress was made.", "controlled",
                usage=ConversationModelUsage.measured(input_tokens=30, output_tokens=10, tool_calls=0))

    runner.model = FaultyTask()
    outcome = asyncio.run(runner.run(spec, call_id="call:actual-fault"))
    assert outcome.status == ("internal_error" if fault == "internal" else "incomplete_work"), (outcome, [repr(call[2]) for call in repair_calls])
    assert outcome.result is None and outcome.retryable is False
    assert len(repair_calls) == 1
    assert repair_calls[0][:2] == (source, spec)
    assert type(repair_calls[0][2]).__name__ == (
        "RuntimeError" if fault == "internal" else "_UnfinishedWorkPlan")
    assert tools.calls == []


@pytest.mark.parametrize("missing_or_changed", [None, "missing", "changed"])
def test_sparse_background_history_advances_all_action_types_without_replay(missing_or_changed):
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions

    source, spec, store, _, _, _, _ = fixture()
    saved = [
        (0, "use_connector_tool", "old-external"),
        (7, "list_reusable_procedures", "old-procedure"),
        (13, "save_work_progress", "old-progress"),
        # The old bug also allowed different providers to occupy the same slot.
        (7, "use_connector_tool", "later-snapshot"),
        (18, "programming_write_file", "old-programming"),
    ]
    executed, restored = [], []

    class DurableActions:
        def __init__(self, name):
            self.action_names = (name,)
        def available_for(self, turn):
            return turn == source
        def active_context(self, turn):
            return ()
        def pending(self, turn, *, step_index):
            candidates = [item for item in saved
                          if item[0] == step_index and item[1] in self.action_names]
            if not candidates:
                return None
            index, name, call_id = candidates[0]
            if name == "save_work_progress" and missing_or_changed == "missing":
                return None
            if name == "save_work_progress" and missing_or_changed == "changed":
                call_id = "different-recorded-call"
            restored.append((index, name, call_id))
            return ConversationActionReceipt(ConversationActionCall(call_id, name, {}),
                {"status": "verified", "result": "Existing receipt; not a new action"})
        def execute(self, turn, call, *, step_index):
            assert step_index > max(item[0] for item in saved)
            executed.append((step_index, call.name))
            return ConversationActionReceipt(call, {"status": "verified"})

    providers = tuple(DurableActions(name) for name in dict.fromkeys(x[1] for x in saved))
    router = BackgroundConnectorActions(providers, tuple(x.action_names[0] for x in providers),
                                        lambda turn: None, 4)
    # Also permits the exact old source to reproduce its contiguous-recovery gap.
    router.recorded_action_slots = lambda: tuple(saved)
    if missing_or_changed:
        for index in range(2):
            assert router.pending_step(source, step_index=index) is not None
        with pytest.raises(ConversationConflict, match="requires reconciliation"):
            router.pending_step(source, step_index=2)
        assert executed == [] and router.calls == 0
        return
    recovered = [router.pending_step(source, step_index=i) for i in range(len(saved))]
    assert [item.call.call_id for item in recovered if item is not None] == [x[2] for x in saved]
    # Historical providers may share physical slot 7, but remain distinct on replay.
    for index in (3, 1, 3):
        assert router.pending_step(source, step_index=index) == recovered[index]
    assert router.receipts == recovered
    assert router.pending_step(source, step_index=len(saved)) is None
    assert router.calls == router.dispatches == 0
    call = ConversationActionCall("new-progress", "save_work_progress", {})
    router.execute_step(source, call, step_index=len(saved))
    assert executed == [(19, "save_work_progress")] and router.calls == 1
    with pytest.raises(ConversationConflict, match="must be recovered"):
        router.execute_step(source, call, step_index=0)
    assert len(executed) == 1


def test_rereading_background_slots_updates_evidence_in_place_without_dispatch(monkeypatch):
    from dataclasses import replace
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions

    source, _, _, tools, *_ = fixture()
    tools.release.set()
    authorized, reads = [], []
    router = BackgroundConnectorActions([tools], tools.action_names, authorized.append, 3)
    saved = [router.execute_step(source, ConversationActionCall(str(i), name, {"page": 1}), step_index=i)
             for i, name in enumerate(tools.action_names)]
    authorized.clear()

    def pending(turn, *, step_index):
        reads.append(step_index)
        assert authorized == [turn] * len(reads)
        return replace(saved[step_index], model_output={"revision": len(reads)})

    monkeypatch.setattr(tools, "pending", pending)
    for index in (0, 1, 0):
        assert router.pending_step(source, step_index=index) == saved[index]
    assert reads == [0, 1, 0] and router.receipts == saved
    assert [r.model_output for r in router.receipts] == [{"revision": 3}, {"revision": 2}]
    assert router.recovered_call_ids == {"0", "1"}
    assert router.calls == len(tools.calls) == 2 and router.dispatches == 0

    # Python equates 1 and True, but the original JSON request must not change.
    saved[0] = replace(saved[0], call=replace(saved[0].call, arguments={"page": True}))
    with pytest.raises(ConversationConflict, match="changed during recovery"):
        router.pending_step(source, step_index=0)
    with pytest.raises(ConversationConflict, match="must be recovered"):
        router.execute_step(source, saved[1].call, step_index=1)
    assert router.receipts[0].model_output == {"revision": 3} and len(tools.calls) == 2


def test_background_recovery_does_not_translate_tool_program_substeps():
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions
    source, spec, store, _, _, _, _ = fixture()
    router = BackgroundConnectorActions((), (), lambda turn: None, 4)
    router.recorded_action_slots = lambda: ((13, "save_work_progress", "old-progress"),)
    substep = 2**40 + (14 << 10) + 1
    assert router._physical_step(substep) == (substep, None)


def test_background_recovery_rejects_another_source_before_reading_any_journal():
    from eva.bootstrap.delegated_digital_runner import _recorded_action_slots
    source, spec, store, _, _, _, _ = fixture()
    foreign = ConversationTurn.private(source.tenant_id, source.installation_id,
        source.principal_id, source.conversation_id, "another-message", "Foreign request", source.occurred_at)
    with pytest.raises(ConversationConflict, match="original source differs"):
        _recorded_action_slots(None, spec, foreign)


def test_sparse_resume_loop_keeps_old_receipts_and_saves_new_progress_after_them(monkeypatch):
    import eva.bootstrap.delegated_digital_runner as module

    source, spec, store, tools, journal, runner, identity = fixture()
    saved = {
        index: ConversationActionReceipt(ConversationActionCall(
            "old-" + str(index), "use_connector_tool", {}),
            {"status": "verified", "result": "Existing step " + str(index)})
        for index in (0, 7, 13)
    }
    progress = {"work_id": "work:previous", "revision": 1,
                "steps": [{"state": "blocked", "evidence": "Previous login check"}]}
    monkeypatch.setattr(module, "load_work_progress", lambda *args: progress)
    router_type = module.BackgroundConnectorActions

    def configured_router(*args, **kwargs):
        kwargs.pop("recorded_action_slots", None)
        router = router_type(*args, **kwargs)
        router.recorded_action_slots = lambda: tuple(
            (index, receipt.call.name, receipt.call.call_id) for index, receipt in saved.items()
            if index <= 13)
        return router

    monkeypatch.setattr(module, "BackgroundConnectorActions", configured_router)
    tools.pending = lambda turn, step_index: saved.get(step_index)
    executed = []

    def save_new_progress(turn, call, *, step_index):
        from eva.application.background_execution import authorize_background_dispatch
        authorize_background_dispatch(turn)
        # Reproduce the real progress ordering guard, without weakening it.
        if step_index <= 13:
            raise ConversationConflict("task progress cannot overwrite a later step")
        executed.append(step_index)
        receipt = ConversationActionReceipt(call, {"status": "verified", "result": "Current result read back"})
        saved[step_index] = receipt
        progress.update(work_id=spec.work_id, revision=2, steps=[{"state": "done"}])
        return receipt

    tools.execute = save_new_progress

    class FinishAfterRecovery:
        def generate(self, *args, **kwargs):
            completed = kwargs.get("completed_action")
            call = (None if completed is not None and completed.call.call_id == "new-current-read"
                    else ConversationActionCall("new-current-read", "use_connector_tool", {}))
            return ConversationModelResult(None if call else "The actual result is complete.", "controlled",
                call, usage=ConversationModelUsage.measured(tool_calls=int(call is not None),
                                                           input_tokens=30, output_tokens=10))

    runner.model = FinishAfterRecovery()
    original_receipts = tuple(saved.items())
    outcome = asyncio.run(runner.run(spec, call_id="call:sparse-resume"))
    assert outcome.status == "succeeded", outcome
    assert executed == [14] and outcome.result.output == "The actual result is complete."
    assert all(saved[index] is receipt for index, receipt in original_receipts)
    assert outcome.usage.completed_model_responses == 2
    assert outcome.usage.tool_calls == 1


def _repair_catalog_fixture(monkeypatch, *, repair=True, native=True, repair_role=None,
                            omitted_grant=None, missing_manager=False,
                            missing_connector=False, model_action=None):
    """Use the existing loop ports with the broad failed repair's capability list."""
    import importlib
    from types import SimpleNamespace
    from uuid import NAMESPACE_URL, uuid5
    import eva.bootstrap.delegated_digital_runner as module
    import eva.bootstrap.background_research as research

    capabilities = (
        "home_assistant_request", "read_home_assistant_inventory", "save_workspace_document",
        "discover_connector_tools", "manage_connected_services", "use_connector_tool",
        "save_work_progress", "manage_own_component_update", "manage_own_runtime_repair",
        "evaluate_own_component_improvement", "compare_own_component_improvements",
        "prepare_own_component_release", "apply_reviewed_component_improvement",
        "get_reviewed_component_application", "read_own_component_source",
        "draft_own_component_improvement", "write_programming_file", "start_programming_process",
        "list_programming_tools", "use_programming_tool", "run_tool_program", "research_current_options",
    )
    capabilities = tuple(name for name in capabilities if name != omitted_grant)
    key = "7" * 64
    source = ConversationTurn.private("tenant", "install", "owner",
        "initiative-task:" + key if native else "chat",
        "initiative-execute:" + key if native else "message",
        "Inspect the bound repair input without changing an installation.",
        NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    runner_path = Path(importlib.import_module(DelegatedDigitalRunner.__module__).__file__)
    profile = DelegatedDigitalProfile("model:test-repair-catalog", "a" * 64, "b" * 64,
        capabilities, (("bootstrap/delegated_digital_runner.py",
                        hashlib.sha256(runner_path.read_bytes()).hexdigest()),))
    origin = {"kind": "eva_initiative", "intent_id": "personal-interest:" + key,
        "thread_id": "intent:personal-interest:" + key, "claim_revision": 2,
        "mandate_sha256": "c" * 64}
    spec = profile.build_spec(
        source={field: getattr(source, field) for field in (
            "tenant_id", "installation_id", "principal_id", "conversation_id", "message_id")} |
            {"audience": {"kind": "private_person", "principal_id": source.principal_id}},
        source_ingress_sha256=canonical_sha256(PostgresConversationJournal._ingress_data(source)),
        work_id="work:eva-initiative:" + key if native else "work:repair-catalog-owner",
        episode_id=str(uuid5(NAMESPACE_URL, "initiative-digital-work:" + canonical_sha256(origin)))
            if native else "episode:repair-catalog-owner",
        generation=1, parent_task_id=origin["intent_id"] if native else "task:repair-catalog-owner",
        owner_principal_id="owner", principal_binding_id="binding:one", task=source.text,
        created_at=NOW, deadline=NOW + timedelta(seconds=300),
        **({"initiative_origin": origin} if native else {}))
    store, journal = Store(), Journal()
    executed, model_calls = [], []

    class Guard:
        turn = source
        _repair_incident_id = "incident:controlled-catalog" if repair else None

        def check(self, turn):
            assert turn == source

        def action_allowed(self, name):
            return name in spec.grant.capability_ids

        def instructions(self):
            return "Inspect only this bound stage. No installation was authorized by this test."

    guard = Guard()
    guard.repair_role = repair_role
    store._native_guard = lambda current: guard

    class BoundTools:
        def __init__(self, names, bound_source, authorize):
            self.action_names, self.source, self.authorize = tuple(names), bound_source, authorize

        def available_for(self, turn):
            self.authorize(turn)
            return turn == self.source

        def active_context(self, turn):
            self.authorize(turn)
            return ()

        def pending(self, turn, *, step_index):
            self.authorize(turn)
            return None

        def execute(self, turn, call, *, step_index):
            from eva.application.background_execution import authorize_background_dispatch
            self.authorize(turn)
            authorize_background_dispatch(turn)
            executed.append(call.name)
            return ConversationActionReceipt(call, {"status": "verified", "result": "controlled"})

        def with_preparation_call_resolver(self, resolver):
            return self

        def resolve_document_call(self, turn, call, step_index):
            return call

        def verify_idle(self):
            return True

        def close(self):
            pass

    improvement_names = (
        "manage_own_component_update", "manage_own_runtime_repair", "evaluate_own_component_improvement",
        "compare_own_component_improvements", "prepare_own_component_release",
        "apply_reviewed_component_improvement", "get_reviewed_component_application",
        "read_own_component_source", "draft_own_component_improvement",
    )
    if missing_manager:
        improvement_names = tuple(name for name in improvement_names if name != "manage_own_runtime_repair")
    programming_names = ("write_programming_file", "start_programming_process",
                         "list_programming_tools", "use_programming_tool")
    connector_names = ("home_assistant_request", "read_home_assistant_inventory", "save_workspace_document",
                       "discover_connector_tools", "manage_connected_services", "use_connector_tool")
    if missing_connector:
        connector_names = tuple(name for name in connector_names if name != "use_connector_tool")
    for name, names in (("BackgroundWorkProgress", ("save_work_progress",)),
                        ("ComponentImprovementActions", improvement_names),
                        ("ProgrammingActions", programming_names),
                        ("ToolProgramActions", ("run_tool_program",))):
        monkeypatch.setattr(module, name, lambda *args, _names=names, **kwargs:
                            BoundTools(_names, args[2], args[3]))
    monkeypatch.setattr(research, "task_research_tools", lambda *args, **kwargs:
                        BoundTools(("research_current_options",), kwargs["turn"], kwargs["authorize"]))

    class FirstModel:
        def generate(self, turn, identity, memory, recent_messages, **kwargs):
            model_calls.append(tuple(kwargs["available_actions"]))
            action = None if model_action is None else ConversationActionCall("controlled-call", model_action, {})
            return ConversationModelResult("The bound model was reached; no repair was applied." if action is None else None,
                "controlled", action, usage=ConversationModelUsage.measured(
                    input_tokens=30, output_tokens=10, tool_calls=int(action is not None)))

    runner = DelegatedDigitalRunner(store, profile, source_loader=lambda _: source,
        memory=_Memory(), model=FirstModel(), identity=IdentityProfile("Eva", "Helpful", ("Be honest",)),
        connector_tools=(BoundTools(connector_names, source, guard.check),),
        journal_factory=lambda *_: journal, clock=lambda: NOW)
    return SimpleNamespace(spec=spec, runner=runner, model_calls=model_calls, executed=executed,
        selected_repair_names=("save_work_progress", *improvement_names, *programming_names))


@pytest.mark.parametrize("repair_role", [None, "original_behavior_oracle"])
def test_repair_broad_grant_reaches_first_model_with_only_repair_tools(monkeypatch, repair_role):
    case = _repair_catalog_fixture(monkeypatch, repair_role=repair_role)
    original = case.spec.to_payload()
    outcome = asyncio.run(case.runner.run(case.spec, call_id="call:repair-catalog"))
    assert case.model_calls, (outcome.status, outcome.error_fingerprint, outcome.usage)
    assert len(case.model_calls) <= case.spec.grant.maximum_model_runs
    assert all(set(names) == set(case.selected_repair_names) for names in case.model_calls)
    assert case.executed == []
    assert outcome.usage.completed_model_responses == len(case.model_calls)
    assert case.spec.to_payload() == original
    assert outcome.result is None  # Reaching a model is not a completed repair.


def test_repair_catalog_cannot_expand_the_original_grant(monkeypatch):
    case = _repair_catalog_fixture(monkeypatch, omitted_grant="read_own_component_source")
    original = case.spec.to_payload()
    asyncio.run(case.runner.run(case.spec, call_id="call:repair-grant-boundary"))
    assert case.model_calls
    assert all("read_own_component_source" not in names for names in case.model_calls)
    assert all("manage_own_runtime_repair" in names for names in case.model_calls)
    assert case.spec.to_payload() == original and case.executed == []


def test_repair_rejects_connector_action_even_when_original_grant_contains_it(monkeypatch):
    case = _repair_catalog_fixture(monkeypatch, model_action="home_assistant_request")
    outcome = asyncio.run(case.runner.run(case.spec, call_id="call:repair-excluded-action"))
    assert len(case.model_calls) == 1
    assert "home_assistant_request" in case.spec.grant.capability_ids
    assert "home_assistant_request" not in case.model_calls[0]
    assert case.executed == [] and outcome.result is None


@pytest.mark.parametrize("missing", ["configured_tool", "admitted_capability"])
def test_repair_without_admitted_and_available_manager_stops_before_model(monkeypatch, missing):
    case = _repair_catalog_fixture(monkeypatch, missing_manager=missing == "configured_tool",
        omitted_grant="manage_own_runtime_repair" if missing == "admitted_capability" else None)
    original = case.spec.to_payload()
    outcome = asyncio.run(case.runner.run(case.spec, call_id="call:repair-manager-missing"))
    assert case.model_calls == [] and case.executed == []
    assert outcome.result is None and case.spec.to_payload() == original


@pytest.mark.parametrize("native", [False, True])
def test_normal_work_still_rejects_an_incomplete_admitted_catalog(monkeypatch, native):
    case = _repair_catalog_fixture(monkeypatch, repair=False, native=native, missing_connector=True)
    outcome = asyncio.run(case.runner.run(case.spec, call_id="call:normal-catalog-incomplete"))
    assert case.model_calls == [] and case.executed == []
    assert outcome.error_fingerprint == hashlib.sha256(
        b"ValueError:background connector catalog differs from admitted capabilities").hexdigest()


def test_normal_native_work_retains_its_complete_admitted_catalog(monkeypatch):
    case = _repair_catalog_fixture(monkeypatch, repair=False)
    asyncio.run(case.runner.run(case.spec, call_id="call:normal-native-catalog"))
    assert case.model_calls
    assert all(set(names) == set(case.spec.grant.capability_ids) for names in case.model_calls)


@pytest.mark.parametrize("after_tool", [False, True])
def test_rate_limit_preserves_completed_steps_without_self_repair(after_tool):
    from eva.adapters.model.contracts import ConversationModelRateLimited
    source, spec, store, tools, journal, runner, identity = fixture()
    tools.release.set()
    failures = []
    runner.failure_observer = lambda *args: failures.append(args)

    class RateLimited:
        def generate(self, *args, **kwargs):
            if after_tool and kwargs.get("completed_action") is None:
                return ConversationModelResult(None, "controlled", ConversationActionCall(
                    "known-read", "use_connector_tool", {}),
                    usage=ConversationModelUsage.measured(input_tokens=30, output_tokens=10, tool_calls=1))
            raise ConversationModelRateLimited("conversation provider rate limited")

    runner.model = RateLimited()
    outcome = asyncio.run(runner.run(spec, call_id="call:rate-limit"))
    assert outcome.status == "provider_transient" and outcome.provider_status_code == 429
    assert outcome.result is None and outcome.retryable is False
    assert outcome.error_fingerprint == hashlib.sha256(
        b"ConversationModelRateLimited:conversation provider rate limited").hexdigest()
    assert len(tools.calls) == int(after_tool)
    assert outcome.usage.tool_calls == (1 if after_tool else None)
    if not after_tool:
        assert outcome.usage.measurement == "unmeasured"
    assert failures == []  # A service limit is not a self-repair incident.


@pytest.mark.parametrize("status,code,expected", [
    ("provider_transient", 429, "failed"),
    ("provider_transient", 503, "ambiguous"),
    ("provider_unavailable", None, "ambiguous"),
    ("timed_out", None, "ambiguous"),
    ("internal_error", 429, "ambiguous"),
])
def test_worker_distinguishes_rejected_model_request_from_uncertain_execution(status, code, expected):
    from types import SimpleNamespace
    from eva.operations.delegated_work_worker import DelegatedWorkWorker
    from eva.adapters.subagents.tool_free_child import ToolFreeChildOutcome
    from eva.contracts.delegated_work import DelegatedWorkUsage
    _, spec, _, _, _, runner, _ = fixture()
    call = SimpleNamespace(spec=spec, call_id="call:classification")
    recorded = []

    class FailureStore:
        def claim_next(self, **kwargs): return object()
        def start_call(self, claim, **kwargs): return call
        def stop_requested(self, call): return False
        def record_failure(self, call, **kwargs): recorded.append(kwargs)

    class FailedRunner:
        async def run(self, *args, **kwargs):
            return ToolFreeChildOutcome(status, None, DelegatedWorkUsage.unmeasured(),
                False, "a" * 64, provider_status_code=code)

    worker = DelegatedWorkWorker(FailureStore(), FailedRunner(), worker_id="worker:test",
        release=runner.profile.release, clock=lambda: NOW)
    assert asyncio.run(worker.run_once()) == expected
    assert len(recorded) == 1 and recorded[0]["ambiguous"] is (expected == "ambiguous")
    assert recorded[0]["error_code"] == status


@pytest.mark.parametrize("error_name,status", [
    ("ConversationModelUsageError", "invalid_usage"),
    ("ConversationModelUnavailable", "provider_unavailable"),
    ("ConversationModelInputBudgetExceeded", "budget_exceeded"),
])
def test_provider_neutral_failures_keep_worker_semantics_without_concrete_adapter(error_name, status):
    from eva.adapters.model import contracts
    _, spec, _, tools, journal, runner, _ = fixture()
    error_type = getattr(contracts, error_name)
    class OtherAdapter:
        def generate(self, *args, **kwargs):
            raise error_type("safe synthetic provider refusal")
    runner.model = OtherAdapter()
    outcome = asyncio.run(runner.run(spec, call_id="call:public-model-failure"))
    assert outcome.status == status and outcome.result is None
    assert outcome.retryable is False
    assert tools.calls == [] and journal.usages == []


@pytest.mark.parametrize("kind,expected_status,expected_failures", [
    ("chained_unavailable", "provider_unavailable", 0),
    ("chained_unreachable", "provider_unavailable", 0),
    ("direct_unreachable", "provider_unavailable", 0),
    ("unchained_conflict", "internal_error", 1),
])
def test_mcp_gateway_unverified_or_unreachable_maps_to_provider_unavailable_without_self_repair(
    kind: str, expected_status: str, expected_failures: int,
) -> None:
    from eva.adapters.connectors.mcp_gateway import McpGatewayToolUnreachable, McpGatewayUnavailable

    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    failures = []
    runner.failure_observer = lambda *args: failures.append(args)

    def fail_execute(turn, call, *, step_index):
        if kind == "chained_unavailable":
            raise ConversationConflict("MCP gateway catalog was not verified") from McpGatewayUnavailable()
        if kind == "chained_unreachable":
            raise ConversationConflict("MCP gateway catalog was not verified") from McpGatewayToolUnreachable("unreachable")
        if kind == "direct_unreachable":
            raise McpGatewayToolUnreachable("unreachable")
        raise ConversationConflict("MCP gateway catalog was not verified")

    tools.execute = fail_execute
    outcome = asyncio.run(runner.run(spec, call_id=f"call:{kind}"))
    assert outcome.status == expected_status
    assert outcome.result is None and outcome.retryable is False
    assert len(failures) == expected_failures


def test_task_model_keeps_static_prefix_before_dynamic_budget_for_prompt_caching() -> None:
    from eva.bootstrap.delegated_digital_runner import _TaskModel

    class Capture:
        def generate(self, *args, self_context=(), **kwargs):
            return self_context

    step = 0

    def dynamic_budget() -> str:
        nonlocal step
        step += 1
        return f"Resterend budget van deze poging: step={step}"

    model = _TaskModel(
        Capture(),
        "Analyseer camerastatus en maak rapport.",
        browser_context=lambda: ("Browser tijdelijk beschikbaar.",),
        corrections=({"instruction": "Houd het beknopt.", "work_id": "work:1"},),
        budget_context=dynamic_budget,
        attempt_work_id="work:2",
    )
    first = model.generate(self_context=("Bestaande context.",))
    model.continuation_feedback = ("Ga door met open stap.",)
    second = model.generate(self_context=("Bestaande context.",))

    assert first[0] == "Bestaande context."
    # All static worker instructions (~3500+ chars) precede dynamic availability/continuation/budget
    assert first[:-2] == second[:-3]
    assert sum(len(part) for part in first[:-2]) > 3500
    assert first[-1].endswith("step=1")
    assert second[-1].endswith("step=2")


def test_internal_tool_rejection_retries_and_succeeds_on_valid_recovery() -> None:
    from eva.bootstrap.delegated_digital_runner import _INTERNAL_TOOL_REJECTION_MARKER

    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()

    class RecoveringModel(Model):
        def __init__(self) -> None:
            self.turns = 0
            self.saw_repair_feedback = False

        def generate(self, turn, identity, memory, recent_messages, **kwargs):
            self.turns += 1
            ctx = " ".join(str(x) for x in kwargs.get("self_context", ()))
            if "Herstel de argumenten" in ctx:
                self.saw_repair_feedback = True
            completed = kwargs.get("completed_action")
            if self.turns == 1 and completed is None:
                return ConversationModelResult(
                    None,
                    "controlled",
                    ConversationActionCall("c1", "use_connector_tool", {}),
                    usage=ConversationModelUsage.measured(tool_calls=1, input_tokens=30, output_tokens=10),
                )
            if self.turns == 2:
                return ConversationModelResult(
                    f"{_INTERNAL_TOOL_REJECTION_MARKER} Zal ik het meteen opnieuw voor je uitvoeren?",
                    "controlled",
                    None,
                    usage=ConversationModelUsage.measured(tool_calls=0, input_tokens=30, output_tokens=10),
                )
            return ConversationModelResult(
                "Oorzaak vastgesteld in live code en geverifieerd.",
                "controlled",
                None,
                usage=ConversationModelUsage.measured(tool_calls=0, input_tokens=30, output_tokens=10),
            )

    model = RecoveringModel()
    runner.model = model
    outcome = asyncio.run(runner.run(spec, call_id="call:recover-rejection"))
    assert outcome.status == "succeeded"
    assert model.saw_repair_feedback is True
    assert outcome.result is not None
    assert "Oorzaak vastgesteld" in outcome.result.output


def test_repeated_internal_tool_rejection_never_marks_task_succeeded() -> None:
    from eva.bootstrap.delegated_digital_runner import _INTERNAL_TOOL_REJECTION_MARKER

    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()

    class StuckRejectionModel(Model):
        def __init__(self) -> None:
            self.turns = 0

        def generate(self, turn, identity, memory, recent_messages, **kwargs):
            self.turns += 1
            if self.turns == 1 and kwargs.get("completed_action") is None:
                return ConversationModelResult(
                    None,
                    "controlled",
                    ConversationActionCall("c1", "use_connector_tool", {}),
                    usage=ConversationModelUsage.measured(tool_calls=1, input_tokens=30, output_tokens=10),
                )
            return ConversationModelResult(
                f"{_INTERNAL_TOOL_REJECTION_MARKER} Zal ik het meteen opnieuw voor je uitvoeren?",
                "controlled",
                None,
                usage=ConversationModelUsage.measured(tool_calls=0, input_tokens=30, output_tokens=10),
            )

    runner.model = StuckRejectionModel()
    outcome = asyncio.run(runner.run(spec, call_id="call:stuck-rejection"))
    assert outcome.status == "incomplete_work"
    assert outcome.result is None





@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("vault", [True, False])
def test_worker_supplies_skill_and_connection_instructions_once(direct, vault):
    from eva.application.skill_guidance import DEVELOPMENT_GUIDANCE, PUBLIC_CONNECTION_GUIDANCE, skill_instructions
    from eva.bootstrap.delegated_digital_runner import _TaskModel

    class Capture:
        def generate(self, *args, self_context=(), **kwargs):
            return "\n".join(self_context)

    names = ("use_connector_tool", "manage_connected_services", "discover_connector_tools")
    names += ("build_and_run_capability",) if direct else ()
    names += ("use_vault_service",) if vault else ()
    context = skill_instructions((PUBLIC_CONNECTION_GUIDANCE,) if vault else (), names, voice=False)
    prompt = _TaskModel(Capture(), "Compare two tables.").generate(self_context=context, available_actions=names)
    assert prompt.count(DEVELOPMENT_GUIDANCE) == prompt.count(PUBLIC_CONNECTION_GUIDANCE) == 1
    if not vault:
        assert all(term in prompt for term in ("tool_id", "arguments_json", "discover_connector_tools"))


def test_diagnostic_worker_context_distinguishes_evidence_from_speedup() -> None:
    from eva.bootstrap.delegated_digital_runner import _TaskModel

    class Capture:
        def generate(self, *args, self_context=(), **kwargs):
            return " ".join(self_context)

    context = _TaskModel(Capture(), "Zoek uit waarom een alledaagse opdracht zo lang duurt.",
                         prior_timing=("model-only-metric",)).generate()
    assert "de route en het falende stadium" in context
    assert "testlooptijd, niet als winst in het gebruikerspad" in context
    assert "Herhaal een externe handeling niet voor diagnose" in context
    assert "geen rechten" in context
    assert "exacte bestanden" in context
    assert "model-only-metric" in context
    assert "Wijzig of installeer geen draaiende component" in context


def test_prior_model_timing_context_is_scoped_read_only_and_projects_no_content(monkeypatch) -> None:
    from contextlib import nullcontext
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import Mock
    from sqlalchemy.dialects import postgresql
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
    from eva.bootstrap.delegated_digital_runner import _prior_model_timing_context

    scoped = Mock()
    monkeypatch.setattr(PostgresOperationalTimeline, "_scope", scoped)
    stamp = datetime(2026, 12, 4, 14, 35, tzinfo=UTC)
    conn = Mock()
    usage = {"measurement": "measured", "model_attempts": 2, "tool_calls": 1,
             "input_tokens": 400, "output_tokens": 20}
    action = {"completed_at": stamp.isoformat(), "fractions": {"private-request": 120},
              "completions": [{"at": stamp.isoformat(), "index": 1, "elapsed_ms": 32,
                               "status": "proof_recorded", "action_sha256": "a" * 64}]}
    conn.execute.return_value.all.return_value = [
        (stamp, {"first_content_ms": 240, "completed_ms": 580}, usage, action),
        (stamp, {"first_content_ms": None, "completed_ms": None}, None, None),
        (stamp, {"first_content_ms": 500, "completed_ms": 100}, usage, action),
    ]
    engine = SimpleNamespace(begin=lambda: nullcontext(conn),
                             url=SimpleNamespace(get_backend_name=lambda: "postgresql"))
    source = ConversationTurn.private("tenant", "installation", "owner", "private-chat",
                                      "diagnostic-request", "This is not projected.",
                                      "2026-12-04T14:37:00Z")
    context = _prior_model_timing_context(engine, source)
    assert len(context) == 1
    assert '"completed_ms":580' in context[0]
    assert '"model_attempts":2' in context[0] and '"step_ms":32' in context[0]
    assert '"recorded_steps":1' in context[0] and '"input_tokens":400' in context[0]
    assert "private-request" not in context[0] and "a" * 64 not in context[0]
    assert '"completed_ms":100' not in context[0]
    assert "niet de totale tijd" in context[0]
    assert all(value not in context[0] for value in ("private-chat", "diagnostic-request", "This is not"))
    scoped.assert_called_once_with(conn)
    statement = conn.execute.call_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert str(compiled).lstrip().startswith("SELECT")
    assert set(compiled.params.values()) >= {
        "owner", "private-chat", "diagnostic-request", "REPLY_COMMITTED", "model_timing",
        "content_compaction", "content_erasure", 3,
    }
    # Missing and invalid step evidence must never be reported as zero latency.
    for bad in (None, {}, {**action, "completed_at": "2027-01-01T10:00:00Z"},
                {**action, "completions": [{**action["completions"][0], "elapsed_ms": True}]}):
        conn.execute.return_value.all.return_value = [
            (stamp, {"first_content_ms": 240, "completed_ms": 580}, {"private": "hidden"}, bad)]
        projected, = _prior_model_timing_context(engine, source)
        assert '"step_ms"' not in projected and "model_attempts" not in projected and "hidden" not in projected
    conn.reset_mock()
    denied = SimpleNamespace(audience=SimpleNamespace(kind="household", principal_id=source.principal_id),
                             principal_id=source.principal_id)
    assert _prior_model_timing_context(engine, denied) == ()
    conn.execute.assert_not_called()


def test_worker_keeps_private_content_out_of_the_legacy_status_file(tmp_path, monkeypatch):
    import json
    from eva.operations.mcp_plugins import UniversalIntegrationHub

    hub = UniversalIntegrationHub(tmp_path)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(hub.mp_dir))
    _, spec, _, tools, _, runner, _ = fixture()

    async def run():
        task = asyncio.create_task(runner.run(spec, call_id="call:one"))
        try:
            assert await asyncio.to_thread(tools.started.wait, 2)
            active = hub.get_task_ledger()["items"][0]
            assert active["status"] == "running"
            assert active["steps"] == []
            assert hub.get_task_ledger(stage_only=True)["items"] == []
        finally:
            tools.release.set()
        outcome = await asyncio.wait_for(task, 3)
        assert outcome.status == "succeeded"
        assert outcome.result is not None
        assert outcome.result.output == "The comparison was stored and read back."
        assert len(tools.calls) == 2

    asyncio.run(run())
    raw = hub.task_ledger_file.read_text(encoding="utf-8")
    row, = json.loads(raw)["tasks"]
    assert row["status"] == "completed"
    assert row["steps"] == [] and "outcome" not in row
    for private_text in (spec.task, "discover_connector_tools", "use_connector_tool", "comparison was stored", "read back"):
        assert private_text not in raw


def _validate_progress(call):
    from eva.adapters.postgres.background_work_progress import progress_descriptor
    from eva.application.schema_validation import validate_schema_value
    validate_schema_value(call.arguments, progress_descriptor().input_schema, "work_progress")


@pytest.mark.parametrize("mode", ["verified", "stuck", "skip_blocker", "duplicate", "unrelated"])
def test_split_blocker_allows_only_a_fresh_scoped_check(monkeypatch, mode):
    from eva.contracts.base import JsonValue
    import eva.bootstrap.delegated_digital_runner as module

    monkeypatch.setattr(Tools, "action_names",
                        (*Tools.action_names, "read_home_assistant_inventory", "save_work_progress"))
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    blocked: dict[str, JsonValue] = {"id": "install", "state": "blocked", "title": "Install", "evidence": "Physical visit needed"}
    plan = {"work_id": spec.work_id, "revision": 1, "steps": [
        blocked, {"id": "inspect", "state": "pending", "title": "Check the room list", "evidence": ""}]}
    monkeypatch.setattr(module, "load_work_progress", lambda *args: plan)
    original_execute = tools.execute
    calls = []
    first = ("use_connector_tool" if mode == "unrelated" else "read_home_assistant_inventory")
    saved = {0: ConversationActionReceipt(ConversationActionCall("old", first, {"section": "entities"}),
                                          {"status": "verified"})}
    monkeypatch.setattr(tools, "pending", lambda turn, *, step_index: saved.get(step_index))

    def execute(turn, call, *, step_index):
        receipt = original_execute(turn, call, step_index=step_index)
        if call.name == "save_work_progress":
            _validate_progress(call)
            plan.update(revision=2, steps=call.arguments["steps"])
        return receipt

    tools.execute = execute

    class CheckOtherSource:
        def generate(self, *args, **kwargs):
            calls.append(kwargs["available_actions"])
            check = any("Eén laatste controle" in item for item in kwargs["self_context"])
            action = None
            if check:
                n = len(calls)
                if n == 2:
                    assert calls[-1] == ("read_home_assistant_inventory",)
                    if mode != "stuck":
                        action = ConversationActionCall("inspect", "read_home_assistant_inventory",
                            {"section": "entities" if mode == "duplicate" else "areas"})
                elif n == 3:
                    assert calls[-1] == ("save_work_progress",)
                    action = ConversationActionCall("save", "save_work_progress", {"steps": [
                        {**blocked, "state": "skipped"} if mode == "skip_blocker" else blocked,
                        {"id": "inspect", "title": "Check the room list", "state": "done",
                         "evidence": "Room list checked"}], "handoff": "Physical visit still needed"})
                else:
                    assert not calls[-1]
            return ConversationModelResult(None if action else "A physical visit is still needed.",
                "controlled", action, usage=ConversationModelUsage.measured(
                    tool_calls=int(action is not None), input_tokens=30, output_tokens=10))

    monkeypatch.setattr(runner, "model", CheckOtherSource())
    outcome = asyncio.run(runner.run(spec, call_id="call:partial"))
    assert outcome.status == "incomplete_work" and outcome.result is None, outcome
    assert plan["steps"][0] == blocked
    if mode == "verified":
        assert [item[1] for item in tools.calls] == ["read_home_assistant_inventory", "save_work_progress"]
        assert plan["steps"][1]["state"] == "done" and len(calls) == 4
    else:
        assert plan["revision"] == 1
        assert len(tools.calls) == int(mode == "skip_blocker")
        assert len(calls) == {"unrelated": 1, "duplicate": 2, "stuck": 2, "skip_blocker": 3}[mode]


def test_saved_blocker_can_be_resolved_inside_existing_attempt(monkeypatch):
    import eva.bootstrap.delegated_digital_runner as module

    monkeypatch.setattr(Tools, "action_names", (*Tools.action_names, "save_work_progress"))
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    plan = {"work_id": spec.work_id, "revision": 0, "steps": []}
    monkeypatch.setattr(module, "load_work_progress", lambda *args: plan)
    original_execute = tools.execute

    def execute(turn, call, *, step_index):
        receipt = original_execute(turn, call, step_index=step_index)
        if call.name == "save_work_progress":
            _validate_progress(call)
            plan.update(revision=step_index+1, steps=call.arguments["steps"])
        return receipt

    tools.execute = execute

    class Alternative:
        def generate(self, *args, **kwargs):
            last = kwargs.get("completed_action")
            action = None
            if last is None:
                action = ConversationActionCall("block", "save_work_progress", {"steps": [
                    {"state": "blocked", "id": "compare", "title": "Compare documents",
                     "evidence": "First source offline"}], "handoff": "Check retained copies"})
            elif any("Je hebt een blokkade genoteerd" in line for line in kwargs["self_context"]):
                action = ConversationActionCall("compare-copies", "use_connector_tool", {"operation": "compare_copies"})
            elif last.call.call_id == "compare-copies":
                action = ConversationActionCall("finish", "save_work_progress", {"steps": [
                    {"state": "done", "id": "compare", "title": "Compare documents",
                     "evidence": "Compared both retained copies"}], "handoff": ""})
            return ConversationModelResult(None if action else "The retained documents agree.",
                "controlled", action, usage=ConversationModelUsage.measured(
                    tool_calls=int(action is not None), input_tokens=30, output_tokens=10))

    monkeypatch.setattr(runner, "model", Alternative())
    outcome = asyncio.run(runner.run(spec, call_id="call:recover"))
    assert outcome.status == "succeeded", outcome
    assert [item[1] for item in tools.calls] == ["save_work_progress", "use_connector_tool", "save_work_progress"]
    assert plan["steps"][0]["state"] == "done"


@pytest.mark.parametrize("terminal", ["done", "skipped"])
def test_progress_note_cannot_clear_a_blocker_with_only_older_evidence(terminal, monkeypatch):
    from eva.application.conversation import ConversationActionInputRejected
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions

    source, _, _, tools, _, _, _ = fixture()
    monkeypatch.setattr(tools, "action_names", (*tools.action_names, "save_work_progress"))
    actions = BackgroundConnectorActions([tools], tools.action_names, lambda _: None, 6)
    tools.release.set()
    def note(state):
        return ConversationActionCall(state, "save_work_progress", {"steps": [{"id": "check", "state": state}]})

    actions.execute_step(source, ConversationActionCall("old", "use_connector_tool", {}), step_index=0)
    actions.execute_step(source, note("blocked"), step_index=1)
    actions.execute_step(source, note("working"), step_index=2)
    actions.execute_step(source, ConversationActionCall("catalog", "discover_connector_tools", {}), step_index=3)
    with pytest.raises(ConversationActionInputRejected, match="nieuwe controle"):
        actions.execute_step(source, note(terminal), step_index=4)
    assert len(tools.calls) == 4
    actions.execute_step(source, ConversationActionCall("new", "use_connector_tool", {}), step_index=4)
    actions.execute_step(source, note(terminal), step_index=5)
    assert len(tools.calls) == 6


def test_worker_budgets_for_proof_and_progress_before_the_final_turn():
    from eva.bootstrap.delegated_digital_runner import _remaining_budget_context
    _, spec, *_ = fixture()
    grant = spec.grant.model_copy(update={"maximum_model_runs":32, "maximum_completed_model_responses":32,
                                         "maximum_tool_calls":31})
    def status(*states):
        call = ConversationActionCall("id", "save_work_progress",
            {"steps":[{"state":s, "evidence":"PRIVATE"} for s in states]})
        return ConversationActionReceipt(call, {"status":"verified"})
    progress = [status("working", "blocked", "done"), status("done","working","blocked","pending")]
    def current(n):
        actual = ConversationModelUsage.measured(model_attempts=n, tool_calls=n-1, input_tokens=100, output_tokens=10)
        value = _remaining_budget_context(grant, actual, calls=n-1, dispatches=n, receipts=progress, observed_at=NOW)
        assert "PRIVATE" not in value
        return _budget_snapshot((value,))["completion"], value
    snapshot, message = current(26)
    assert snapshot == dict(action_turns_before_reply=5, open_steps=3, blocked_steps=1,
                            progress_update_needed=True, spare_turns_after_check_and_progress=3)
    assert "Reserveer één actie" in message
    assert current(29)[0]["spare_turns_after_check_and_progress"] == 0
    assert current(31)[0]["action_turns_before_reply"] == 0
    assert "geen ruimte meer" in current(31)[1]
    progress.append(status("done","skipped","done","done"))
    assert not current(30)[0]["progress_update_needed"]
    assert "Reserveer één actie" not in current(30)[1]
    grant = grant.model_copy(update={"maximum_completed_model_responses":28})
    assert current(26)[0]["action_turns_before_reply"] == 1


def test_no_repair_task_after_exact_grant_exhaustion_on_unverified_reply():
    _, spec, _, tools, journal, runner, _ = fixture()
    repairs = []
    runner.failure_observer = lambda *args: repairs.append(type(args[-1]).__name__)

    class LastReply(Model):
        def generate(self, *args, **kwargs):
            return ConversationModelResult("Ik heb nog geen bevestiging.", "controlled",
                usage=ConversationModelUsage.measured(input_tokens=spec.grant.maximum_input_tokens,
                                                      output_tokens=8, tool_calls=0))

    runner.model = LastReply()
    outcome = asyncio.run(runner.run(spec, call_id="call:last-reply"))
    assert outcome.status == "budget_exceeded" and outcome.result is None and not outcome.retryable
    assert outcome.failure_report == "Ik heb nog geen bevestiging."
    assert outcome.usage.input_tokens == spec.grant.maximum_input_tokens
    assert len(journal.usages) == 1 and not tools.calls
    assert repairs == []


def test_unconfirmed_external_result_does_not_start_code_repair(monkeypatch):
    import eva.bootstrap.delegated_digital_runner as module

    _, spec, _, tools, journal, runner, _ = fixture()
    tools.release.set()
    repairs = []
    runner.failure_observer = lambda *args: repairs.append(args)
    # A verified part does not establish that the combination was successful.
    monkeypatch.setattr(module, "_has_completed_tool_evidence", lambda receipts: len(receipts) == 1)

    class PartialResult(Model):
        def generate(self, *args, **kwargs):
            if any("geen gecontroleerde taakresultaten" in item for item in kwargs["self_context"]):
                return ConversationModelResult("One document was checked. The comparison is incomplete.",
                    "controlled", usage=ConversationModelUsage.measured(input_tokens=30, output_tokens=10, tool_calls=0))
            return super().generate(*args, **kwargs)

    runner.model = PartialResult()
    outcome = asyncio.run(runner.run(spec, call_id="call:missing-comparison"))
    assert outcome.status == "incomplete_work" and outcome.result is None and not outcome.retryable
    assert outcome.failure_report == "One document was checked. The comparison is incomplete."
    assert len(journal.usages) == 4 and len(tools.calls) == outcome.usage.tool_calls == 2
    assert repairs == []
