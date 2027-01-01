"""Actual sandbox protocol with controlled durable service receipts; no provider traffic."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from tests.application.test_delegated_digital_runner import controlled_persistence

import pytest
from eva.adapters.postgres.tool_program_actions import ToolProgramActions, NAME
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationConflict
from eva.contracts.canonical_json import canonical_sha256

class Timeline:
    def __init__(self): self.rows = {}
    def events(self, thread): return self.rows.get(thread, [])
    def create_thread(self, **kw):
        assert not self.events(kw["thread_id"])
        return self.transition(expected_revision=0, **kw)
    def transition(self, expected_revision, **kw):
        rows = self.rows.setdefault(kw["thread_id"], [])
        assert len(rows) == expected_revision
        rows.append(SimpleNamespace(sequence=len(rows)+1, event_type=kw["event_type"], payload={"data":kw["data"]}))

class Client:
    image_id = "sha256:" + "a"*64
    def __init__(self, directory): self.directory, self.rounds = directory, 0
    def execute(self, source, input_data):
        self.rounds += 1
        path = self.directory / "program.py"; path.write_text(source)
        raw = json.dumps(input_data, ensure_ascii=False, sort_keys=True, separators=(",",":"),allow_nan=False).encode()
        r = subprocess.run([sys.executable,"-I","-B",str(path)],input=raw,capture_output=True,timeout=5)
        return {"contract":"EvaIsolatedProcedureExecution/v1","image_id":self.image_id,
            "source_sha256":hashlib.sha256(source.encode()).hexdigest(),
            "input_sha256":hashlib.sha256(raw).hexdigest(),
            "result":{"exit_code":r.returncode,"timed_out":False,"cancelled":False,
                "stdout_truncated":False,"stderr_truncated":False,
                "stdout":r.stdout.decode(),"stderr":r.stderr.decode()}}

class Actions:
    calls = dispatches = 0
    def __init__(self): self.saved, self.effects, self.receipts = {}, [], []
    def pending_step(self, turn, *, step_index):
        r=self.saved.get(step_index)
        if r:self.receipts.append(r)
        return r
    def execute_step(self, turn, call, *, step_index):
        assert step_index not in self.saved
        self.effects.append((call.name,call.arguments,step_index))
        r=ConversationActionReceipt(call,{"status":"verified","value":call.arguments.get("value",7)})
        self.saved[step_index]=r;self.receipts.append(r)
        return r

@pytest.fixture
def fixture(tmp_path):
    source=SimpleNamespace(tenant_id="tenant",installation_id="installation")
    spec=SimpleNamespace(execution_id="work:original",source=SimpleNamespace(model_dump=lambda **k:{"message":"original"}),source_ingress_sha256="b"*64,grant=SimpleNamespace(maximum_tool_calls=31))
    timeline,client,actions=Timeline(),Client(tmp_path),Actions()
    state={"stopped":False,"checks":0,"dispatches":0}
    def authorize(turn):
        assert turn is source;state["checks"]+=1
        if state["stopped"]:raise ConversationConflict("stopped")
    def dispatch(turn):authorize(turn);state["dispatches"]+=1
    def build():return ToolProgramActions(None,spec,source,authorize,dispatch,lambda:None,
        actions=lambda:actions,allowed_names={"first_service","second_service"},client=client,timeline=timeline)
    return SimpleNamespace(source=source,spec=spec,timeline=timeline,client=client,actions=actions,state=state,build=build)

def call(source):return ConversationActionCall("outer",NAME,{"source":source,"input_json":"{\"value\":9}"})

PROGRAM="""a=eva_tools.call('first_service',value=input_data['value'])
b=eva_tools.call('second_service',value=a['value']+1)
print(b['value'])"""

@pytest.mark.parametrize("tool", [
    "configured-catalog-" + "a" * 32 + ":" + "f" * 64,
    "eva-stored-result:" + "d" * 64 + ":" + "e" * 64,
])
def test_program_routes_opaque_catalog_and_result_ids_through_normal_authorization(fixture, tool):
    from eva.application.connector_receipts import parse_connector_arguments

    f = fixture
    plan = call(f"print(eva_tools.call({tool!r}, query='café', options={{'count':2}})['value'])")
    adapter = f.build()
    refused = adapter.execute(f.source, plan, step_index=1)
    assert refused.output["program_result"]["error"]["code"] == "tool_not_admitted"
    assert not f.actions.effects

    # Only the ordinary connector route can service the alias. No dynamic
    # handler is selected by the program or by a stored reader identifier.
    adapter.allowed = frozenset({"use_connector_tool"})
    receipt = adapter.execute(f.source, plan, step_index=2)
    assert receipt.output["program_result"]["output"].strip() == "7"
    assert adapter.execute(f.source, plan, step_index=2) == receipt
    assert len(f.actions.effects) == 1
    name, args, _ = f.actions.effects[0]
    assert name == "use_connector_tool"
    assert parse_connector_arguments(ConversationActionCall("check", name, args)) == (
        tool, {"options": {"count": 2}, "query": "café"}
    )


def test_two_services_and_replay_never_repeat_effects(fixture):
    f=fixture;adapter=f.build();c=call(PROGRAM)
    r=adapter.execute(f.source,c,step_index=3)
    assert r.output["program_result"]["output"].strip()=="10"
    assert [x[0] for x in f.actions.effects]==["first_service","second_service"]
    assert f.client.rounds==3 and f.state["dispatches"]==3
    assert min(x[2] for x in f.actions.effects)>2**32
    assert adapter._substep(3,0)!=adapter._substep(4,0)
    assert f.build().pending(f.source,step_index=3)==r
    assert f.build().execute(f.source,c,step_index=3)==r
    assert len(f.actions.effects)==2 and f.client.rounds==3


@pytest.mark.parametrize("broken", ["exit", "null"])
def test_failed_first_local_round_allows_fresh_evidence_and_no_program_retry(fixture, broken):
    from eva.adapters.connectors.delegated_completion import completed_tool_evidence, interrupted_program_notice

    f = fixture
    run = f.client.execute

    def invalid(*args):
        report = run(*args)
        if broken == "null":
            report["result"] = None
        else:
            report["result"].update(exit_code=1, stderr="private diagnostic")
        return report

    f.client.execute = invalid
    adapter = f.build()
    assert adapter.available_action_names(f.source) == (NAME,)
    result = adapter.execute(f.source, call(PROGRAM))
    f.actions.receipts.append(result)
    assert not adapter.available_action_names(f.source)
    assert result.output["program_result"]["subcalls"] == 0
    assert "private diagnostic" not in repr(result)
    assert adapter.pending(f.source) == adapter.execute(f.source, call(PROGRAM)) == result
    assert f.client.rounds == 1 and not f.actions.effects

    def receipt(name, **extra):
        return ConversationActionReceipt(ConversationActionCall(name, name, {}), {"status": "verified", **extra})

    catalog = receipt("discover_connector_tools")
    assert not completed_tool_evidence([catalog, result, catalog])
    notice = interrupted_program_notice([result, catalog])
    assert notice is not None and "vóór" in notice
    latest = receipt("run_tool_program", program_result={
        "state": "execution_failed", "subcalls": 1, "error": {"code": "tool_not_admitted"}})
    assert interrupted_program_notice([result, catalog, latest]) is None
    for next_step in (receipt("read_home_assistant_inventory"), receipt("use_connector_tool"),
                      receipt("run_reusable_procedure", operation_result={
                          "contract": "ProcedureReferenceAction/v1", "status": "execution_completed"})):
        assert completed_tool_evidence([result, catalog, next_step])
        assert interrupted_program_notice([result, catalog, next_step]) is None


@pytest.mark.parametrize("pending", [True, False])
def test_bad_frame_never_frees_a_program_after_a_dispatched_write(fixture, pending):
    from eva.application.tool_program import ToolProgramRejected

    f = fixture
    run = f.client.execute
    execute = f.actions.execute_step

    def interrupted(*args, **kwargs):
        execute(*args, **kwargs)
        raise RuntimeError("after dispatch")

    def invalid(*args):
        report = run(*args)
        if f.client.rounds > 1:
            report["result"].update(stdout="not a frame")
        return report

    f.client.execute = invalid
    if pending:
        f.actions.execute_step = interrupted
        with pytest.raises(RuntimeError, match="after dispatch"):
            f.build().execute(f.source, call(PROGRAM))
    with pytest.raises(ToolProgramRejected):
        f.build().execute(f.source, call(PROGRAM))
    assert f.build().pending(f.source) is None
    assert len(f.actions.effects) == 1


@pytest.mark.usefixtures("controlled_persistence")
@pytest.mark.parametrize("recover", [True, False])
@pytest.mark.parametrize("wrong_route", [True, False])
def test_worker_switches_to_a_direct_tool_in_the_original_run(tmp_path, monkeypatch, recover, wrong_route):
    import asyncio

    import eva.bootstrap.delegated_digital_runner as runner_module
    from eva.application.conversation import ConversationModelResult, ConversationModelUsage
    from tests.application.test_delegated_digital_runner import Tools, fixture as worker_fixture

    original = Tools.action_names
    monkeypatch.setattr(Tools, "action_names", (*original, NAME))
    _, spec, _, tools, _, runner, _ = worker_fixture()
    tools.action_names = original
    tools.release.set()
    local = Client(tmp_path)
    run = local.execute

    def invalid(*args):
        report = run(*args)
        report["result"].update(stdout="invalid", stderr="private diagnostic")
        return report

    if not wrong_route:
        monkeypatch.setattr(local, "execute", invalid)
    timeline = Timeline()
    monkeypatch.setattr(runner_module, "ToolProgramActions", lambda *a, **kw:
                        ToolProgramActions(*a, **kw, client=local, timeline=timeline))

    class Model:
        turns = 0

        def generate(self, *args, **kwargs):
            self.turns += 1
            step = None
            if self.turns == 1:
                step = call("eva_tools.call('direct_only')" if wrong_route else "print('local')")
            if self.turns == 2:
                proof = kwargs["completed_action"].output["program_result"]
                assert proof["state"] == "execution_failed" and not proof["subcalls"]
                if recover:
                    step = ConversationActionCall("read", "use_connector_tool", {"tool_id": "direct"})
            return ConversationModelResult(None if step else "Result checked", "controlled", step,
                usage=ConversationModelUsage.measured(tool_calls=int(step is not None), input_tokens=20, output_tokens=10))

    monkeypatch.setattr(runner, "model", Model())
    outcome = asyncio.run(runner.run(spec, call_id="call:direct"))
    assert local.rounds == 1, outcome
    if recover:
        assert outcome.status == "succeeded", outcome
        assert [x[1] for x in tools.calls] == ["use_connector_tool"]
    else:
        assert outcome.status == "incomplete_work" and outcome.result is None, outcome
        assert "vóór" in outcome.failure_report and "private diagnostic" not in outcome.failure_report

@pytest.mark.parametrize("mutation",["source","input_json","call_id"])
def test_program_binding_cannot_drift(fixture,mutation):
    f=fixture;c=call(PROGRAM);f.build().execute(f.source,c,step_index=2)
    args=dict(c.arguments)
    if mutation in args:
        value = args[mutation]
        assert isinstance(value, str)
        args[mutation] = value + " "
    changed=ConversationActionCall("changed" if mutation=="call_id" else c.call_id,c.name,args)
    with pytest.raises(ConversationConflict,match="replay differs"):
        f.build().execute(f.source,changed,step_index=2)
    assert len(f.actions.effects)==2

def test_stop_after_first_service_prevents_second(fixture):
    f=fixture;original=f.actions.execute_step
    def effect(*args,**kwargs):
        r=original(*args,**kwargs);f.state["stopped"]=True;return r
    f.actions.execute_step=effect
    with pytest.raises(ConversationConflict,match="stopped"):
        f.build().execute(f.source,call(PROGRAM))
    assert len(f.actions.effects)==1 and f.client.rounds==1

def test_crash_after_effect_before_program_receipt_recovers_same_effect(fixture):
    f=fixture;original=f.actions.execute_step
    def effect(*args,**kwargs):
        r=original(*args,**kwargs)
        if len(f.actions.effects)==1:raise RuntimeError("host crash after service committed")
        return r
    f.actions.execute_step=effect
    with pytest.raises(RuntimeError,match="host crash"):
        f.build().execute(f.source,call(PROGRAM))
    f.actions.execute_step=original
    r=f.build().execute(f.source,call(PROGRAM))
    assert r.output["program_result"]["output"].strip()=="10"
    assert len(f.actions.effects)==2

def test_uncertain_effect_is_not_bypassed_after_resume(fixture):
    f=fixture;attempts=[]
    def uncertain(turn,call,*,step_index):
        attempts.append(step_index)
        r=ConversationActionReceipt(call,{"status":"uncertain"})
        f.actions.saved[step_index]=r
        return r
    f.actions.execute_step=uncertain
    with pytest.raises(ConversationConflict,match="did not confirm"):
        f.build().execute(f.source,call(PROGRAM))
    with pytest.raises(ConversationConflict,match="did not confirm"):
        f.build().execute(f.source,call(PROGRAM))
    assert len(attempts)==1

def test_unknown_action_does_not_dispatch(fixture):
    f=fixture
    adapter = f.build()
    names = (NAME, "direct_only", "first_service")
    guidance, = adapter.conversation_instructions(f.source, names)
    assert "first_service" in guidance and "direct_only" not in guidance and "second_service" not in guidance
    assert not adapter.conversation_instructions(f.source, names[1:])
    plan = call("eva_tools.call('install_whatever')")
    receipt = adapter.execute(f.source, plan)
    assert receipt.output["program_result"]["subcalls"] == 0
    assert receipt.output["program_result"]["error"]["code"] == "tool_not_admitted"
    f.actions.receipts.append(receipt)
    assert not adapter.available_action_names(f.source)
    assert f.build().execute(f.source, plan) == receipt
    assert not f.actions.effects and f.client.rounds == 1

def test_invalid_tool_after_write_does_not_release_retry(fixture):
    f = fixture
    plan = call(PROGRAM.replace("second_service", "unknown"))
    for _ in range(2):
        with pytest.raises(ConversationConflict, match="unadmitted"):
            f.build().execute(f.source, plan)
    assert len(f.actions.effects) == 1

def test_program_stdout_does_not_prove_service_completion(fixture):
    from eva.adapters.connectors.delegated_completion import completed_tool_evidence
    f=fixture;r=f.build().execute(f.source,call("print('verified')"))
    assert r.output["status"]=="verified"
    assert completed_tool_evidence([r]) is False


def test_float_json_data_uses_executor_json_binding_without_new_contract_restriction(fixture):
    f=fixture;c=ConversationActionCall("float",NAME,{"source":"print(input_data['value'] * 2)","input_json":'{"value":1.5}'})
    r=f.build().execute(f.source,c)
    assert r.output["program_result"]["output"].strip()=="3.0"
    assert not f.actions.effects


def test_oversize_local_history_is_actionable_not_an_ambiguous_task_failure(fixture):
    from eva.adapters.connectors.delegated_completion import completed_tool_evidence
    f=fixture;original=f.actions.execute_step
    def large(*args,**kwargs):
        r=original(*args,**kwargs)
        r=ConversationActionReceipt(r.call,{"status":"verified","value":"x"*33000})
        from eva.adapters.postgres.connector_results import ConnectorResults, _encoded, retained_action_body
        body=retained_action_body(r);raw=_encoded(body)
        capture=object.__new__(ConnectorResults);capture._bytes=lambda identifier: (raw,hashlib.sha256(raw).hexdigest())
        manifest=capture._manifest("a"*64,body);manifest.update(preview="",preview_omitted=True)
        projection={"contract":"EvaRetainedActionBodyModelView/v1", "source":{
            "thread_id":"original","call_id":r.call.call_id,"step_index":kwargs["step_index"],
            "observation_key":"action_body","receipt_sha256":canonical_sha256(r.output),
            "proof_sha256":canonical_sha256(None),"source_ingress_sha256":"b"*64},"manifest":manifest}
        r=ConversationActionReceipt(r.call,r.output,model_output={"ancestor_model_projection":projection})
        f.actions.saved[kwargs["step_index"]]=r
        return r
    f.actions.execute_step=large
    c=call(PROGRAM);r=f.build().execute(f.source,c)
    assert r.output["program_result"]["state"]=="input_not_transferable"
    assert len(f.actions.effects)==1 and f.client.rounds==1
    readers=r.output["program_result"]["retained_readers"]
    assert len(readers)==1 and readers[0]["reader"]["action"]=="use_connector_tool"
    assert "preview" not in readers[0] and len(json.dumps(readers))<8192
    assert completed_tool_evidence([r]) is False
    assert f.build().pending(f.source)==r
    assert f.client.rounds==1
    # A later independently verified result may finish the same task; the
    # refused transfer itself supplies no success evidence.
    later=ConversationActionReceipt(ConversationActionCall("later","service",{}),{"status":"verified"})
    assert completed_tool_evidence([r,later]) is True


@pytest.mark.parametrize("source,code", [
    ("a=eva_tools.call('first_service'); print(a['missing'])", "user_exception"),
    ("a=eva_tools.call('first_service'); print('x'*17000)", "stdout_bound"),
])
def test_expected_local_failure_is_retained_context_not_task_success_or_retry(fixture, source, code):
    from eva.adapters.connectors.delegated_completion import completed_tool_evidence
    f=fixture; c=call(source); r=f.build().execute(f.source,c)
    assert r.output["program_result"]["state"]=="execution_failed"
    assert r.output["program_result"]["error"]["code"]==code
    assert r.output["program_result"]["subcalls"]==1
    assert len(f.actions.effects)==1 and f.client.rounds==2
    assert completed_tool_evidence([*f.actions.receipts,r]) is False
    assert f.build().execute(f.source,c)==r
    assert len(f.actions.effects)==1 and f.client.rounds==2
    later=ConversationActionReceipt(ConversationActionCall("later","service",{}),{"status":"verified"})
    assert completed_tool_evidence([*f.actions.receipts,r,later]) is True


@pytest.mark.usefixtures("controlled_persistence")
@pytest.mark.parametrize("remaining", [0, 1, 2, 3])
def test_program_dispatch_limit_closes_before_another_admission(tmp_path, monkeypatch, remaining):
    import asyncio
    import eva.bootstrap.delegated_digital_runner as runner_module
    from eva.application.background_execution import authorize_background_dispatch
    from eva.application.conversation import ConversationModelResult, ConversationModelUsage
    from tests.application.test_delegated_digital_runner import Tools, fixture as worker_fixture

    original = Tools.action_names
    monkeypatch.setattr(Tools, "action_names", (*original, NAME))
    _, spec, _, tools, _, runner, _ = worker_fixture()
    tools.action_names = original
    tools.release.set()
    local, timeline = Client(tmp_path), Timeline()
    monkeypatch.setattr(runner_module, "ToolProgramActions", lambda *a, **kw:
                        ToolProgramActions(*a, **kw, client=local, timeline=timeline))

    class Model:
        def generate(self, turn, *args, **kwargs):
            # Previous host work consumed dispatches independently of model steps.
            for _ in range(spec.grant.maximum_tool_calls - remaining):
                authorize_background_dispatch(turn)
            step = call("eva_tools.call('use_connector_tool', tool_id='first')\n"
                        "eva_tools.call('use_connector_tool', tool_id='second')")
            return ConversationModelResult(None, "controlled", step,
                usage=ConversationModelUsage.measured(tool_calls=1, input_tokens=20, output_tokens=10))

    monkeypatch.setattr(runner, "model", Model())
    outcome = asyncio.run(runner.run(spec, call_id="call:limit"))
    assert outcome.status == "budget_exceeded" and outcome.result is None, outcome
    assert outcome.failure_report and "niet gestart" in outcome.failure_report
    from eva.application.work_failure_notice import checked_explanation
    work = SimpleNamespace(state="failed", error_code=outcome.status, error_fingerprint=outcome.error_fingerprint,
                           failure_report=outcome.failure_report)
    assert checked_explanation(work) == outcome.failure_report
    work.failure_report += " Unverified text."
    assert checked_explanation(work) is None
    if not remaining:
        assert not tools.calls and not timeline.rows
        return
    rows, = timeline.rows.values()
    expected = int(remaining >= 2)
    assert len(tools.calls) == expected
    assert sum(row.event_type == "PROGRAM_SUBCALL_REQUESTED" for row in rows) == expected
    assert rows[-1].event_type == "PROGRAM_COMPLETED"
    result = rows[-1].payload["data"]["output"]["program_result"]
    assert result["error"]["code"] == "step_limit"
    assert result["subcalls"] == len(result["receipt_manifest"]) == expected
    assert not result["semantic_success_verified"]


@pytest.mark.parametrize("found", [True, False])
def test_local_page_cannot_supply_missing_external_proof(found):
    from eva.adapters.connectors.delegated_completion import completed_tool_evidence, interrupted_program_notice
    from eva.adapters.postgres.connector_results import READER_PREFIX

    page = ConversationActionReceipt(ConversationActionCall("page", "use_connector_tool",
        {"tool_id": READER_PREFIX + "a"*64 + ":" + "b"*64}),
        {"status": "verified", "source": "stored_connector_result", "external_state_verified": False,
         "result": {"found": found, "external_state_verified": False}})
    verified = ConversationActionReceipt(ConversationActionCall("read", "use_connector_tool", {}),
                                         {"status": "verified", "result": "read back"})
    interrupted = ConversationActionReceipt(call(PROGRAM), {"status": "verified", "program_result": {
        "contract": "EvaTaskToolProgram/v1", "state": "execution_failed", "subcalls": 0,
        "error": {"code": "step_limit"}, "receipt_manifest": []}})
    assert not completed_tool_evidence([page])
    assert completed_tool_evidence([verified, page])
    assert not completed_tool_evidence([interrupted, page])
    assert interrupted_program_notice([interrupted, verified]) is None


@pytest.mark.parametrize("calls,dispatches,capacity", [(0, 0, 15), (24, 24, 3), (29, 0, 1), (12, 30, 0)])
def test_program_capacity_reserves_final_local_round(calls, dispatches, capacity, monkeypatch):
    from eva.bootstrap.delegated_digital_runner import _remaining_budget_context
    from eva.application.conversation import ConversationModelUsage
    from tests.application.test_delegated_digital_runner import Tools, fixture as worker_fixture, _budget_snapshot

    monkeypatch.setattr(Tools, "action_names", (*Tools.action_names, NAME))
    _, spec, *_ = worker_fixture()
    actual = ConversationModelUsage.measured(tool_calls=1, input_tokens=20, output_tokens=10)
    grant = spec.grant.model_copy(update={"maximum_tool_calls": 31})
    context = _remaining_budget_context(grant, actual, calls=calls, dispatches=dispatches)
    assert _budget_snapshot((context,))["remaining"]["program_external_calls"] == capacity
