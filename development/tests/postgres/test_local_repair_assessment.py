"""Real isolated admission, simulated programming service, no host execution."""
import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from eva.adapters.postgres import component_improvement_actions as components
from eva.adapters.postgres.initiative_execution import InitiativeMandateDenied
from eva.adapters.postgres.programming_actions import ProgrammingActions
from eva.adapters.postgres.self_repair import current_repair_binding
from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.application.self_repair import RepairObservation
from eva.bootstrap.runtime_repair_work import admit_repair_assessment
from eva.contracts.canonical_json import canonical_sha256
from eva.operations import local_repair_assessment as stage
from tests.postgres.test_isolated_repair_grant import (
    NOW, admitted, costless_native, database, isolated, native_digital, postgres_engine, started,
)
from tests.postgres.test_native_initiative_digital_work import result

ORACLE, REVIEW = "original_behavior_oracle", "independent_review"


def setup(isolated, tmp_path, monkeypatch, role):
    f, repair, original_turn, journal, _ = isolated
    name = "application/example.py"
    source, replacement = "def example(): return 1\n", "def example(): return 2\n"
    original = tmp_path / name
    original.parent.mkdir()
    original.write_text(source)
    digest = hashlib.sha256(source.encode()).hexdigest()
    observation = RepairObservation("a"*64, ((name, "example:1", digest),))
    incident = repair.observe(original_turn, observation)["incident_id"]

    def start():
        f.claim = f.interests.claim_next(tenant_id=original_turn.tenant_id,
            installation_id=original_turn.installation_id, now=NOW)
        return started(f, admitted(f)[1])

    builder = start()
    f.store.record_success(builder, result(builder), now=NOW)
    binding = current_repair_binding(f.auth, incident, now=NOW)
    sources = {name: digest}
    target_data: dict = {"failure": binding, "sources": sources}
    target = canonical_sha256(target_data)
    data = {"target_id": target, "role": role, "incident_id": incident, "sources": sources,
            "candidate": None, "oracle": None, "comparison": None}
    oracle = {"contract": "EvaIndependentRuntimeRepairCases/v1", "target_id": target,
              "original_case_id": "first", "cases": [
                  {"id": case, "driver_source": "from eva.application.example import example\ndef run(): return example()",
                   "expected": {"kind": "value", "value": 2}} for case in ("first", "second")]}
    pins = {}
    output = oracle
    if role == REVIEW:
        candidate = {"contract": "EvaRuntimeRepairCandidate/v1", "target_id": target,
            "diagnosis": "fictional change", "files": [{"path": name, "baseline_sha256": digest,
                "candidate_sha256": hashlib.sha256(replacement.encode()).hexdigest(),
                "candidate_content": replacement}]}
        comparison: dict = {"target_id": target, "state": "awaiting_independent_review",
                      "candidate_sha256": canonical_sha256(candidate), "oracle_sha256": canonical_sha256(oracle)}
        data.update(oracle=oracle, candidate=candidate, comparison=comparison)
        pins = {"candidate_sha256": canonical_sha256(candidate), "comparison_sha256": canonical_sha256(comparison)}
        output = {"contract": "EvaIndependentRuntimeRepairReview/v1", "target_id": target,
                  **pins, "decision": "reject", "behavioral_reason": "Synthetic driver", "findings": []}
    admit_repair_assessment(f.auth, f.service, incident_id=incident, role=role,
                            target_id=target, sources=sources, source_root=tmp_path, **pins)
    call = start()
    spec = call.spec
    guard, turn = f.auth.bind_work(spec)
    inputs = tmp_path / "inputs"
    path = inputs / target / (role + ".json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data))
    path.chmod(0o640)
    from eva.adapters.postgres import initiative_execution
    monkeypatch.setattr(stage, "datetime", initiative_execution.datetime)
    monkeypatch.setattr(stage, "_ROOT_UID", os.getuid())
    monkeypatch.setenv("EVA_REPAIR_STAGE_INPUT", str(inputs))
    monkeypatch.setenv("EVA_LOCAL_REPAIR_PROPOSALS", "1")
    monkeypatch.setattr("eva.adapters.connectors.programming_workspace.configured_programming_workspace",
                        lambda: object())
    monkeypatch.setattr(components, "configured_component_evaluator", lambda: None)
    worker = components.ComponentImprovementActions(f.control._engine, spec, turn,
        guard.check, guard.check, lambda: NOW, repair_guard=guard)
    worker.root = tmp_path
    files = {}

    def request(session, workspace, kind, *, name=None, arguments=None, request_id=None):
        assert (session, workspace) == (program.session_key, program.workspace_key)
        if kind == "status":
            return {"idle": True}
        assert arguments is not None
        key = arguments["path"]
        if name == "write_file":
            prefix = files[key] if arguments["mode"] == "append" else ""
            files[key] = prefix + arguments["content"]
            text = "written"
        else:
            assert name == "read_file"
            text = files.get(key, "")[arguments["offset"]:][:arguments["length"]]
        return {"content": [{"text": text}], "isError": False}

    program = ProgrammingActions(f.control._engine, spec, turn, guard.check, guard.check,
                                 lambda: NOW, client=SimpleNamespace(request=request))
    worker.repair_workspace = program
    return SimpleNamespace(native=f, original_turn=original_turn, journal=journal, name=name,
        source=source, replacement=replacement, original=original, builder=builder, binding=binding,
        data=data, output=output, call=call, spec=spec, turn=turn, path=path, worker=worker,
        files=files, request=request, program=program)


def describe(f):
    return f.worker.execute(f.turn, ConversationActionCall("read", components.REPAIR,
                            {"action": "describe"}), step_index=0)


@pytest.mark.parametrize("role", [ORACLE, REVIEW])
def test_local_assessment_needs_its_own_file_and_current_evidence(isolated, tmp_path, monkeypatch, role):
    f = setup(isolated, tmp_path, monkeypatch, role)
    receipt = describe(f)
    assert receipt.output["operation_result"]["role"] == role
    assert f.files["/workspace/repair/source/eva/" + f.name] == f.source
    assert f.original_turn.text not in str(f.files)
    assert components.READ not in f.worker.available_action_names(f.turn)
    if role == ORACLE:
        assert len(f.files) == 1
        assert "candidate" not in str(receipt)
    else:
        for name in ("comparison", "candidate", "oracle"):
            assert json.loads(f.files["/workspace/repair/review-input/" + name + ".json"]) == f.data[name]
    with pytest.raises(ConversationConflict):
        f.worker.execute(f.turn, ConversationActionCall("bad", components.REPAIR,
                         {"action": "submit"}), step_index=1)
    assert not stage.has_stage_evidence([receipt], role)
    path = "/workspace/repair/" + ("oracle.json" if role == ORACLE else "review.json")
    write = f.program.execute(f.turn, ConversationActionCall("save", "write_programming_file",
        {"path": path, "mode": "rewrite", "content": json.dumps(f.output)}), step_index=2)
    assert not stage.has_stage_evidence([write], role)
    assert stage.verify_output(f.worker, f.turn, [receipt, write]) == canonical_sha256(f.output)
    f.files[path] = json.dumps({**f.output, "target_id": "b"*64})
    with pytest.raises(ValueError):
        stage.verify_output(f.worker, f.turn, [receipt, write])
    from eva.bootstrap.runtime_repair_host import _stage_metadata
    f.native.store.record_success(f.call, result(f.call), now=NOW)
    meta = _stage_metadata(f.native.auth, f.native.service, f.native.store, f.binding, f.spec.work_id, require_running=False)
    f.files.clear()
    assert stage.read_output(f.native.auth, meta) == f.output
    for changed in ({"role": REVIEW if role == ORACLE else ORACLE}, {"usage_measured": False},
                    {"task_id": f.builder.work_id}, {"result_sha256": "a" * 64}):
        with pytest.raises(ValueError):
            stage.read_output(f.native.auth, {**meta, **changed})
    f.journal.request_turn_stop(f.original_turn)
    with pytest.raises(ValueError):
        stage.read_output(f.native.auth, meta)


@pytest.mark.parametrize("fault", ["leak", "hash", "oracle", "source", "writable", "owner"])
def test_invalid_stage_never_seeds_workspace(isolated, tmp_path, monkeypatch, fault):
    f = setup(isolated, tmp_path, monkeypatch, REVIEW if fault in {"hash", "oracle"} else ORACLE)
    if fault == "leak":
        f.data["candidate"] = {"untrusted": True}
    elif fault == "hash":
        f.data["comparison"]["state"] = "altered"
    elif fault == "oracle":
        f.data["oracle"]["cases"][0]["expected"]["value"] = 3
    elif fault == "source":
        f.original.write_text(f.replacement)
    elif fault == "writable":
        f.path.chmod(0o660)
    else:
        monkeypatch.setattr(stage, "_ROOT_UID", os.getuid() + 1)
    f.path.write_text(json.dumps(f.data))
    with pytest.raises(ValueError):
        describe(f)
    assert not f.files


@pytest.mark.parametrize("role,valid", [(ORACLE, True), (REVIEW, True), (REVIEW, False)])
def test_local_worker_completion_requires_stage_document(isolated, tmp_path, monkeypatch, role, valid):
    import asyncio
    from eva.application.conversation import ConversationModelResult, ConversationModelUsage, IdentityProfile
    from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner

    f = setup(isolated, tmp_path, monkeypatch, role)
    monkeypatch.setattr("eva.application.component_improvements._INSTALLED_ROOT", tmp_path)
    monkeypatch.setattr("eva.adapters.postgres.programming_actions.configured_programming_workspace",
                        lambda: SimpleNamespace(request=f.request, close=lambda session: None))
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.delenv("EVA_DELEGATED_WORKER_ID", raising=False)

    class Model:
        def generate(self, turn, identity, memory, recent_messages, **kwargs):
            prior = kwargs.get("completed_action")
            if prior is None:
                call = ConversationActionCall("read", components.REPAIR, {"action": "describe"})
            elif prior.call.name == components.REPAIR:
                path = prior.output["operation_result"]["output_file"]
                call = ConversationActionCall("write", "write_programming_file",
                    {"path": path, "mode": "rewrite", "content": json.dumps(f.output if valid else {})})
            else:
                call = None
            return ConversationModelResult(None if call else "Synthetic assessment saved.",
                "synthetic-test", call, usage=ConversationModelUsage.measured(
                    input_tokens=30, output_tokens=10, tool_calls=int(call is not None)))

    runner = DelegatedDigitalRunner(f.native.store, f.native.profile, source_loader=None, memory=None,
        model=Model(), identity=IdentityProfile("Eva", "Helpful", ("Be honest",)),
        connector_tools=(), clock=lambda: NOW)
    outcome = asyncio.run(runner.run(f.spec, call_id=f.call.call_id))
    assert outcome.status == ("succeeded" if valid else "incomplete_work")
    events = f.native.auth.timeline.events("local-repair-assessment:" + f.spec.sha256)
    assert len(events) == int(valid)
    if valid:
        assert events[0].payload["data"]["document"] == f.output


def test_stop_during_assessment_handoff(isolated, tmp_path, monkeypatch):
    f = setup(isolated, tmp_path, monkeypatch, REVIEW)

    def interrupted(*args, **kwargs):
        response = f.request(*args, **kwargs)
        f.journal.request_turn_stop(f.original_turn)
        return response

    f.program.client.request = interrupted
    with pytest.raises(InitiativeMandateDenied):
        describe(f)
    assert list(f.files) == ["/workspace/repair/source/eva/" + f.name]
    assert not f.native.auth.timeline.events("local-repair-assessment:" + f.spec.sha256)
