"""A fictional correction, a verified recovery attempt and a one-use worktree proposal."""
from dataclasses import replace
from datetime import datetime, UTC
import hashlib
import json
import subprocess
import sys
import tempfile
from unittest.mock import Mock

import pytest

from eva.application.conversation import ConversationModelUsage, ConversationActionCall as Call, ConversationActionReceipt as Receipt
from eva.application.practice_skill import CaseResult, feature, improves, PACKAGE_RUNNER
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
from eva.operations.aide2_decisions import decision_for, owner_report, scope_key, update
from eva.operations.aide2_practice import bind_proposal, eligible
from eva.operations.mcp_plugins.ops_sandbox_tools import OpsSandboxMixin
from tests.application.test_contact_model import turn


class FixtureRunner:
    """Only for this module's built-in package. No external files or actual events."""
    calls = 0

    def execute(self, script, data):
        assert script == PACKAGE_RUNNER
        assert "scope_sha256" not in repr(data) and "event_sha256" not in repr(data)
        self.calls += 1
        with tempfile.TemporaryDirectory() as root:
            run = subprocess.run([sys.executable, "-I", "-c", script.replace("/tmp/eva-", root + "/eva-")],
                                 input=json.dumps(data), capture_output=True, text=True, timeout=5, check=True)
        return dict(contract="EvaIsolatedProcedureExecution/v1", input_sha256=canonical_sha256(data),
                    source_sha256=hashlib.sha256(script.encode()).hexdigest(),
                    result=dict(stdout=run.stdout, exit_code=0, timed_out=False, cancelled=False,
                                stdout_truncated=False, stderr_truncated=False, elapsed_ms=31))


@pytest.fixture
def practice(tmp_path, monkeypatch):
    user = turn()
    engine = Aide2SelfEvolutionEngine(runtime_root=tmp_path)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(engine.mp_dir))
    scope = scope_key(user.tenant_id, user.installation_id, user.principal_id)
    update(engine, engine.mp_dir, [scope], [], 0, datetime.now(UTC))
    row = dict(event_sha256="b" * 64, scope_sha256=scope, outcome="step_failed",
               task_outcome="unknown", steps=2, signal="conflict", elapsed_ms=456)
    return user, engine, row


def conflict():
    return Receipt(Call("first", "change", {"resource": "fixture"}), {
        "status": "failed", "durable": True, "verification_conflict": True})


def follow(user, *, ok=False, resource="fixture"):
    advice, trace = decision_for(user, conflict())
    assert advice and trace
    trace.advised(changed=True, elapsed_ms=17, usage=ConversationModelUsage.measured(
        input_tokens=7, output_tokens=2, tool_calls=1))
    call = Call("next", "independent_read", {"resource": resource})
    trace.result(call, Receipt(call, {"durable": True, "status": "verified",
                 "proof": {"evidence": {"operation_kind": "read", "observation": {"ok": ok}}}}))


def test_tree_scope_repeat_failure_and_reassessment(practice):
    user, engine, row = practice
    runner = FixtureRunner()
    engine.sync_practice([row], executor=runner)
    engine.sync_practice([row], executor=runner)
    assert runner.calls == 2
    doc = json.loads(engine.state_file.read_text())
    incident, = doc["incidents"]
    assert incident["practice"] == row
    assert row["event_sha256"] not in repr(engine.summary())
    tree, = doc["trees"].values()
    node, = tree["nodes"]
    assert node["passed"] and node["score"] > 0 and node["hypothesis"]
    assert node["metrics"]["before_errors"] > node["metrics"]["after_errors"]
    assert tree["best_node_id"] == node["node_id"]
    other = turn(principal="else")
    for guest in (other, replace(user, conversation_id="household:guest:test")):
        assert decision_for(guest, conflict()) == ((), None)
    request = dict(actie="stel_kern_pr_voor", doel_pad_of_id=incident["incident_id"], nieuwe_code_of_json="{}")
    assert not bind_proposal(user, request)
    follow(user, resource="another")
    assert not bind_proposal(user, request)
    follow(user)
    assert not bind_proposal(other, request)
    assert not eligible(engine, request)
    assert bind_proposal(user, request)
    assert not eligible(engine, dict(request, nieuwe_code_of_json="altered"))
    assert eligible(engine, request) and not eligible(engine, request)
    assert bind_proposal(user, request)
    follow(user, ok=True)
    assert not eligible(engine, request)
    assert not bind_proposal(user, request)
    stats = owner_report(engine.mp_dir)["impact"][0]
    assert stats["changed_elapsed_ms"] == 51 and stats["changed_measured"] == 3
    assert stats["changed_output_tokens"] == 6 and stats["changed_input_tokens"] == 21
    engine.sync_practice([row, dict(row, signal="resumed", outcome="step_verified")], executor=runner)
    tree, = json.loads(engine.state_file.read_text())["trees"].values()
    assert tree["nodes"][-1]["parent_node_id"] == node["node_id"]
    engine.sync_practice([], executor=runner)
    assert decision_for(user, conflict()) == ((), None)
    assert not json.loads(engine.state_file.read_text())["trees"]


def test_incomplete_execution_never_counts_as_skill_failure(practice):
    user, engine, row = practice
    bad = Mock()
    bad.execute.return_value = {"result": {}}
    engine.sync_practice([row], executor=bad)
    assert not decision_for(user, conflict())[0]
    assert not engine.mark_incident_resolved("outcome_replay", "ignore")
    assert not json.loads(engine.state_file.read_text())["trees"]
    with pytest.raises(ValueError):
        engine.sync_practice([dict(row, text="fictional")], executor=bad)
    assert "fictional" not in engine.state_file.read_text()
    for action in ("zelf_update_broncode", "rollback_laatste_update"):
        assert OpsSandboxMixin().handle_aide2_tool({"actie": action}, autonomous=True)["ok"] is False


def test_discovery_and_reads_require_actual_evidence():
    read = Receipt(Call("a", "discover_tools", {}), {"status": "verified", "durable": True,
                                                     "proof": {"observed": {"ok": True}}})
    assert not feature(read, None, None)
    assert feature(read, read, None) == "verified:repeated_catalog"
    assert not feature(Receipt(Call("b", "read", {}), read.output), None, None)
    assert feature(Receipt(read.call, dict(read.output, resumed_read=True)), None, None) == "verified:prepared_read"


def test_speed_never_offsets_a_regression_or_a_tie():
    base = (CaseResult(True, 0, 3), CaseResult(False, 1, 2))
    assert not improves(base, base)
    assert not improves(base, base[:1])
    assert not improves(base, (CaseResult(False, 0, 1), CaseResult(True, 0, 1)))
    assert not improves(base, (CaseResult(True, 0, 4), CaseResult(True, 0, 1)))
    assert improves(base, (CaseResult(True, 0, 2), base[1]))
    assert improves(base, (base[0], CaseResult(False, 0, 2)))
