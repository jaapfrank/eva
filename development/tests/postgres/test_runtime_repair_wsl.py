"""Private host inspection of a real PostgreSQL handoff with a synthetic builder."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
from types import SimpleNamespace

import pytest

from eva.adapters.postgres import component_improvement_actions as actions
from eva.application.conversation import ConversationActionCall
from eva.bootstrap import runtime_repair_host as host, runtime_repair_work, runtime_repair_wsl as wsl
from tests.postgres.test_isolated_repair_grant import (
    NOW, admitted, costless_native, database, isolated, native_digital, postgres_engine, started,
)
from tests.postgres.test_native_initiative_digital_work import result


def test_collect_only_retained_measured_submission(isolated, monkeypatch, tmp_path):
    f, repair, turn, journal, observation = isolated
    name = "application/example.py"
    original, changed = "def example(): return 1\n", "def example(): return 2\n"
    def digest(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()
    (tmp_path / "application").mkdir()
    (tmp_path / name).write_text(original)
    dependency = "application/other.py"
    (tmp_path / dependency).write_text(original)
    observation = replace(observation, frames=((name, "example:1", digest(original)),
        (dependency, "example:1", digest(original)), ("operations/forbidden.py", "example:1", "c" * 64)))
    incident = repair.observe(turn, observation)["incident_id"]
    f.claim = f.interests.claim_next(tenant_id=turn.tenant_id, installation_id=turn.installation_id, now=NOW)
    _, work = admitted(f)
    call = started(f, work)
    guard, source = f.auth.bind_work(work.spec)
    monkeypatch.setattr(host, "_context", lambda *_: nullcontext((f.auth, f.service, f.store, None)))
    monkeypatch.setattr(wsl, "_INSTALLED_ROOT", tmp_path)
    monkeypatch.setenv("EVA_LOCAL_REPAIR_PROPOSALS", "1")
    monkeypatch.setattr("eva.adapters.connectors.programming_workspace.configured_programming_workspace",
                        lambda: object())
    monkeypatch.setattr(actions, "configured_component_evaluator", lambda: None)
    worker = actions.ComponentImprovementActions(f.control._engine, work.spec, source, guard.check,
                                                  guard.check, lambda: NOW, repair_guard=guard)
    worker.root = tmp_path
    candidate = {}
    def request(*args, **kwargs):
        return {"content": [{"text": json.dumps(candidate)}], "isError": False}
    monkeypatch.setattr(worker, "repair_workspace", SimpleNamespace(spec=work.spec, verify_idle=lambda: True,
        session_key="test", workspace_key="test", client=SimpleNamespace(request=request)))
    def step(index: int, action: str):
        receipt = worker.execute(source, ConversationActionCall(str(index), actions.REPAIR, {"action": action}),
                                 step_index=index)
        return dict(receipt.output)["operation_result"]
    candidate.update(contract="EvaRuntimeRepairCandidate/v1", target_id=step(0, "status")["target_id"],
        diagnosis="Fictional example", files=[{"path": name, "baseline_sha256": digest(original),
        "candidate_sha256": digest(changed), "candidate_content": changed}])
    assert step(1, "submit")["accepted"]
    assert wsl.collect() == []
    f.store.record_success(call, result(call, "PRIVATE_BUILDER_REPLY"), now=NOW)
    item, = wsl.collect()
    assert set(item) == {"binding", "candidate", "meta", "sources"}
    assert item["sources"] == {dependency: digest(original), name: digest(original)}
    assert item["candidate"] == candidate and item["meta"]["task_id"] == work.spec.work_id
    assert "PRIVATE_BUILDER_REPLY" not in str(item) and turn.text not in str(item)
    scope = item["binding"]["scope_sha256"]
    assert wsl.call("binding", incident_id=incident, scope_sha256=scope) == item["binding"]
    with pytest.raises(ValueError):
        wsl.call("binding", incident_id=incident, scope_sha256="b" * 64)
    (tmp_path / dependency).write_text(changed)
    assert wsl.collect() == []
    (tmp_path / dependency).write_text(original)
    with monkeypatch.context() as m:
        saved = f.store.load
        m.setattr(f.store, "load", lambda *a, **k: replace(saved(*a, **k), retention_until=NOW))
        assert wsl.collect() == []
    with monkeypatch.context() as m:
        m.setattr(f.service, "_clock", lambda: NOW + timedelta(days=8))
        with pytest.raises(RuntimeError, match="owner binding is not current"):
            wsl.collect()
    monkeypatch.setattr(runtime_repair_work, "__file__", str(tmp_path / "bootstrap/runtime_repair_work.py"))
    stage = wsl.call("admit_assessment", incident_id=incident, scope_sha256=scope,
        role="original_behavior_oracle", sources=item["sources"], target_id=candidate["target_id"],
        candidate_sha256=None, comparison_sha256=None)
    assert stage["status"] == "adopted"
    journal.request_turn_stop(turn)
    assert wsl.collect() == []
