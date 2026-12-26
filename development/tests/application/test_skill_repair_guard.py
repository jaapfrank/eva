"""Synthetic skill repairs with local executors. No external service or proposal model."""
from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import Mock

import pytest

from eva.adapters.connectors import procedure_execution
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.skill_evaluation import check_regressions
from eva.operations.mcp_plugins.skill_maintenance import check_skills
from eva.operations.mcp_plugins.skill_runner import SkillCalculationError

CID = "double_fixture"
INITIAL = "def run_capability(ctx, params): return {'double': params['x'] * 2}"
COMPATIBLE = "def run_capability(ctx, params): return {'double': params.get('x', params.get('value')) * 2}"
OLD = [{"x": n, "_expect": {"double": 2*n}} for n in (1, 2)]
NEW = [{"value": n, "_expect": {"double": 2*n}} for n in (3, 4)]
ALL = [*OLD, *NEW]


class LocalProcedure:
    """Exercise the configured procedure wire protocol entirely in a local child."""
    @staticmethod
    def execute(source, payload):
        child = subprocess.run([sys.executable, "-I", "-c", source], input=json.dumps(payload) + "\n",
                               encoding="utf-8", capture_output=True, timeout=10, env={}, check=False)
        assert not child.stderr
        return {"result": {"exit_code": child.returncode, "stdout": child.stdout}}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(procedure_execution, "configured_procedure_executor", lambda: None)
    return UniversalIntegrationHub(tmp_path)


def prepare(hub, pending=NEW):
    result = hub.handle_capability_tool({"capability_id": CID, "action": "create_or_update", "python_code": INITIAL,
        "params_json": json.dumps({"x": 17, "_checks": OLD})}, autonomous=True)
    assert result["ok"] and result["verified"]
    hub.aide2.queue_skill_check(CID, result["code_sha256"], pending)
    return hub.capabilities_dir / f"{CID}.json"


def tree(hub):
    return json.loads(hub.aide2.state_file.read_bytes())["trees"][f"cap_{CID}"]


@pytest.mark.parametrize("configured", [False, True])
def test_changed_input_repairs_once_and_retains_all_old_and_new_checks(hub, monkeypatch, configured):
    if configured:
        monkeypatch.setattr(procedure_execution, "configured_procedure_executor", LocalProcedure)
    path = prepare(hub)
    previous = tree(hub)["best_node_id"]
    proposal = Mock(return_value=COMPATIBLE)
    report = check_skills(hub, proposer=proposal)
    assert report["repaired"] == 1 and report["passed"] == 4 and not report["failed"]
    proposal.assert_called_once_with(ALL[1:])
    assert json.loads(path.read_bytes())["regression_cases"] == ALL
    assert tree(hub)["best_node_id"] != previous and not hub.aide2.pending_skill_checks()
    for field in ("x", "value"):
        response = hub.handle_capability_tool({"capability_id": CID, "action": "run",
            "params_json": json.dumps({field: 97})}, autonomous=True)
        assert response["output"] == {"double": 194}
    assert check_skills(hub, proposer=proposal)["model_calls"] == 0


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("expression", ["params['private_text']", "1 / 0", "1 + 'text'"])
def test_typed_failure_never_exports_exception_details(hub, monkeypatch, configured, expression):
    if configured:
        monkeypatch.setattr(procedure_execution, "configured_procedure_executor", LocalProcedure)
    code = "def run_capability(ctx, params): return {'double': " + expression + "}"
    with pytest.raises(SkillCalculationError) as failure:
        hub._run_isolated_capability(capability_id=CID, service_id="", source_code=code,
                                     params={"x": 1}, evaluation_only=True)
    assert failure.value.args == ()
    report = check_regressions(hub, cid=CID, code=code, cases=OLD)
    assert report["calculation_errors"] == len(OLD) and not report["interrupted"]
    assert "private_text" not in repr(report) and "KeyError" not in repr(report)


@pytest.mark.parametrize("wire", [
    {"exit_code": 125}, {"timed_out": True}, {"cancelled": True},
    {"exit_code": 1}, {"stdout_truncated": True}, {"stderr_truncated": True},
    {"stdout": "KeyError: changed field"}, {"stdout": '{"rpc":"calculation_error","detail":"unknown"}'},
])
def test_executor_failures_or_malformed_responses_never_authorize_repair(hub, monkeypatch, wire):
    path = prepare(hub)
    before = path.read_bytes()
    client = Mock()
    client.execute.return_value = {"result": {"exit_code": 0, "stdout": '{"rpc":"calculation_error"}', **wire}}
    monkeypatch.setattr(procedure_execution, "configured_procedure_executor", lambda: client)
    proposal = Mock()
    report = check_skills(hub, proposer=proposal)
    assert report["failed"] == 1 and path.read_bytes() == before
    proposal.assert_not_called()


def test_untyped_error_mixed_with_proved_errors_never_causes_rewrite(hub, monkeypatch):
    path = prepare(hub)
    before = path.read_bytes()
    proposal = Mock()
    errors = [SkillCalculationError(), RuntimeError("KeyError: x"), {"double": 0}, {"double": 0}]
    monkeypatch.setattr(hub, "_run_isolated_capability", Mock(side_effect=errors))
    assert check_skills(hub, proposer=proposal)["failed"] == 1
    assert path.read_bytes() == before
    proposal.assert_not_called()


def test_keys_without_an_exact_expected_output_cannot_trigger_repair(hub):
    path = prepare(hub, pending=[{"value": 3, "_expect_keys": ["double"]}])
    before = path.read_bytes()
    proposal = Mock()
    assert check_skills(hub, proposer=proposal)["failed"] == 1
    assert path.read_bytes() == before
    proposal.assert_not_called()


@pytest.mark.parametrize("interrupted", [False, True])
def test_second_pass_failure_preserves_previous_source_selection_incident_and_checks(hub, monkeypatch, interrupted):
    path = prepare(hub)
    before = json.loads(path.read_bytes())
    original_node = tree(hub)["best_node_id"]
    pending = hub.aide2.pending_skill_checks()
    run = hub._run_isolated_capability
    tested = []

    def unstable(**kwargs):
        if kwargs["source_code"] == COMPATIBLE:
            tested.append(kwargs["params"])
            if len(tested) == len(ALL) + 1:
                assert json.loads(path.read_bytes())["python_code"] == INITIAL
                assert tree(hub)["best_node_id"] == original_node
                if interrupted:
                    raise OSError
                return {"double": -1}
        return run(**kwargs)

    monkeypatch.setattr(hub, "_run_isolated_capability", unstable)
    proposal = Mock(return_value=COMPATIBLE)
    report = check_skills(hub, proposer=proposal)
    assert report["failed"] == 1 and report["repaired"] == 0
    assert len(tested) == (len(ALL) + 1 if interrupted else len(ALL) * 2)
    after = json.loads(path.read_bytes())
    assert {k: after[k] for k in before} == before
    assert tree(hub)["best_node_id"] == original_node
    assert hub.aide2.pending_skill_checks() == pending
    incidents = json.loads(hub.aide2.state_file.read_bytes())["incidents"]
    assert any(item["source"] == f"capability:{CID}" and item["status"] == "open" for item in incidents)
    # A transport interruption may be retried in a later pass. A rejected candidate cannot loop.
    monkeypatch.setattr(hub, "_run_isolated_capability", run)
    assert check_skills(hub, proposer=proposal)["repaired"] == int(interrupted)
    assert proposal.call_count == 1 + int(interrupted)


def test_partial_evidence_still_blocks_reuse_while_leaving_code_unchanged(hub):
    path = prepare(hub, pending=[])
    record = json.loads(path.read_bytes())
    hub.aide2.clear_skill_check(CID, record["code_sha256"])
    record["regression_cases"].append({"x": 5, "_expect_keys": ["missing"]})
    path.write_text(json.dumps(record))
    proposal = Mock()
    assert check_skills(hub, proposer=proposal)["failed"] == 1
    proposal.assert_not_called()
    assert json.loads(path.read_bytes()) == record
    assert hub.aide2.pending_skill_checks()[CID]["cases"] == record["regression_cases"]
    denied = hub.handle_capability_tool({"capability_id": CID, "action": "run",
                                       "params_json": '{"x":8}'}, autonomous=True)
    assert denied["status"] == "pending_checks"
