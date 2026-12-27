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
from tests.operations.test_aide2_pr_proposal import engine as draft_engine  # noqa: F401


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
    follow(turn(message="other-object"), resource="another")
    assert not bind_proposal(user, request)
    follow(user)
    assert not bind_proposal(other, request)
    assert not eligible(engine, request)
    assert bind_proposal(user, request)
    assert not eligible(engine, dict(request, nieuwe_code_of_json="altered"))
    assert eligible(engine, request) and not eligible(engine, request)
    assert bind_proposal(user, request)
    follow(turn(message="confirmation"), ok=True)
    assert not eligible(engine, request)
    assert not bind_proposal(user, request)
    stats = owner_report(engine.mp_dir)["impact"][0]
    actual = owner_report(engine.mp_dir, scopes=[row["scope_sha256"]])["practice"]
    assert actual == dict(incidents=1, trials=1, advised=3, verified=1, failed=1, unresolved=1,
                          timed=3, elapsed_ms=51, measured=3, input_tokens=21, output_tokens=6, tool_calls=3)
    assert not owner_report(engine.mp_dir, scopes=["a" * 64])
    assert "practice" not in owner_report(engine.mp_dir)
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


def test_only_bound_private_trial_can_reach_real_draft(practice, tmp_path, draft_engine):
    import asyncio
    from eva.adapters.connectors.mcp_gateway import McpGatewayToolPlanner
    from eva.application.conversation import ConversationConflict
    from eva.operations.appliance_mcp_gateway import _invoke_raw
    from eva.operations.mcp_plugins import UniversalIntegrationHub
    from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog
    from eva.providers.mcp_gateway import parse_mcp_gateway_catalog

    user, engine, row = practice
    engine.sync_practice([row], executor=FixtureRunner())
    key = json.loads(engine.state_file.read_text())["incidents"][0]["incident_id"]
    from tests.operations.test_aide2_pr_proposal import FILE as path, TARGET as test
    repo = draft_engine.repo_root
    hub = UniversalIntegrationHub(tmp_path)
    hub.aide2 = Aide2SelfEvolutionEngine(runtime_root=tmp_path, repo_root=repo)
    name = "aide2_zelfontwikkeling_en_herstel"
    spec = next(s for s in parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))
                if s.descriptor.name == name)
    planner = McpGatewayToolPlanner((spec,), {(name, phase): spec.descriptor.input_schema for phase in ("execute", "observe")})
    call = Call("draft", name, dict(actie="stel_kern_pr_voor", doel_pad_of_id=key, pas_direct_toe=True,
        hypothese_of_doel="Reproduceer voorbeeldfout", test_cases_of_pytest=test,
        nieuwe_code_of_json=json.dumps({path: "VALUE = 2\n"})))
    with pytest.raises(ConversationConflict):
        asyncio.run(planner.prepare(user, call))
    follow(user)
    with pytest.raises(ConversationConflict):
        asyncio.run(planner.prepare(turn(principal="else"), call))
    prepared = asyncio.run(planner.prepare(user, call))
    result = _invoke_raw(hub, name, prepared.arguments)
    assert result["ok"] and not result["installed"] and not result["pr_url"], result
    assert result["evidence"]["tests"] == {test: 1} and not result["image_rehearsal_passed"]
    assert (repo / path).read_text() == "VALUE = 1\n"
    assert not _invoke_raw(hub, name, prepared.arguments)["ok"]


def test_tool_or_account_alone_cannot_identify_the_previous_object():
    from eva.operations.aide2_decisions import same_subject
    def connector(prefix, key):
        return Call("a", "use_connector_tool", {"tool_id": prefix + ":" + "c"*64,
                    "arguments_json": json.dumps({"entity_id": key})})
    first = connector("fixture", "lamp.1")
    assert same_subject(first, connector("fixture", "lamp.1"))
    assert not same_subject(first, connector("fixture", "lamp.2"))
    assert not same_subject(first, connector("other", "lamp.1"))
    inbox = Call("a", "read_personal_source", {"service_id": "mail", "kind": "latest_received_email"})
    sent = Call("b", "read_personal_source", {"service_id": "mail", "kind": "latest_sent_email"})
    assert not same_subject(inbox, sent)
    assert not same_subject(inbox, inbox)


def test_live_envelopes_require_adapter_owned_read_evidence(practice):
    user, engine, row = practice
    engine.sync_practice([row], executor=FixtureRunner())
    observation = {"contract": "EvaMailMessage/v1", "summary": {"message_id": "fixture"}}
    for i, evidence in enumerate([
        {"source": "external_email_read", "observation_sha256": canonical_sha256(observation)},
        {"source": "mcp_gateway_read", "observation_sha256": "0"*64},
        {"source": "mcp_gateway_invocation_response", "operation_kind": "read"},
        {"source": "home_assistant_read", "external_state_verified": False}
    ]):
        _, trace = decision_for(replace(user, message_id=f"check-{i}"), conflict())
        trace.advised(changed=True)
        request = Call("read", "lookup", {"resource": "fixture"})
        trace.result(request, Receipt(request, {"durable": True, "status": "verified",
                     "proof": {"evidence": {**evidence, "observation": observation}}}))
    counts = owner_report(engine.mp_dir, scopes=[row["scope_sha256"]])["practice"]
    assert counts["advised"] == 4 and counts["verified"] == 1 and counts["unresolved"] == 3


def test_losing_later_read_proof_revokes_earlier_escalation(practice):
    from eva.application.practice_skill import attempt_key
    user, engine, row = practice
    engine.sync_practice([row], executor=FixtureRunner())
    follow(user)
    incident = json.loads(engine.state_file.read_text())["incidents"][0]
    args = dict(actie="stel_kern_pr_voor", doel_pad_of_id=incident["incident_id"], nieuwe_code_of_json="{}")
    digest = attempt_key(row["scope_sha256"], user.conversation_id, user.message_id, "first")
    later = dict(row, event_sha256="e"*64, recheck=(digest, "failed"))
    engine.sync_practice([row, later], executor=FixtureRunner())
    assert bind_proposal(user, args)
    engine.sync_practice([row], executor=FixtureRunner())
    assert not eligible(engine, args) and not bind_proposal(user, args)
    assert not owner_report(engine.mp_dir, scopes=[row["scope_sha256"]])["practice"]["advised"]
