"""Exercise ordinary creation, persisted failure, background repair and reuse."""
import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.skill_maintenance import check_skills, owner_report, schedule_check

BASE = "def run_capability(ctx, params):\n    return {'absolute': params['x']}"
CID = "absolute_value"


def regression(hub):
    created = hub.handle_capability_tool({
        "action": "create_or_update", "capability_id": CID, "python_code": BASE,
        "params_json": json.dumps({"x": 919191, "_checks": [
            {"x": x, "_expect": {"absolute": x}} for x in (2, 3, 0)]}),
    })
    assert created.get("ok"), created
    result = hub.handle_aide2_tool({
        "actie": "evolueer_vaardigheid", "doel_pad_of_id": CID, "nieuwe_code_of_json": BASE,
        "test_cases_of_pytest": json.dumps([{"x": -4, "_expect": {"absolute": 4}}]),
        "pas_direct_toe": True,
    })
    assert not result["installed"] and CID in hub.aide2.pending_skill_checks(), result


def repeat(hub):
    return hub.handle_capability_tool({"action": "run", "capability_id": CID,
                                       "params_json": json.dumps({"x": -17})})


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_PROCEDURE_EXECUTION_CLIENT_FILE", raising=False)
    return UniversalIntegrationHub(tmp_path)


def test_learn_repair_and_reuse_after_reopening(hub, tmp_path):
    regression(hub)
    proposer = Mock(return_value=BASE.replace("params['x']", "abs(params['x'])"))
    reopened = UniversalIntegrationHub(tmp_path)
    stats = check_skills(reopened, proposer=proposer)
    assert stats["passed"] == 4 and stats["repaired"] == stats["model_calls"] == 1
    assert len(proposer.call_args.args[0]) == 3  # independent holdout
    assert repeat(UniversalIntegrationHub(tmp_path))["output"] == {"absolute": 17}
    assert not hub.aide2.pending_skill_checks()
    tree = json.loads(hub.aide2.state_file.read_bytes())["trees"]["cap_" + CID]
    assert tree["best_node_id"] == tree["nodes"][-1]["node_id"]
    assert check_skills(hub, proposer=proposer)["model_calls"] == 0
    proposer.assert_called_once()
    assert owner_report(hub.mp_dir)["uses"] == 1
    assert not schedule_check(hub, datetime.now(UTC), proposer=proposer)
    assert "919191" not in (hub.capabilities_dir / (CID + ".json")).read_text()
    assert "919191" not in hub.aide2.state_file.read_text()


def test_preserve_previous_when_candidate_only_fits_visible_cases(hub):
    regression(hub)
    bad = BASE.replace("params['x']", "0 if params['x'] == 2 else abs(params['x'])")
    proposer = Mock(return_value=bad)
    assert check_skills(hub, proposer=proposer)["failed"] == 1
    assert check_skills(hub, proposer=proposer)["model_calls"] == 0
    assert hub.handle_capability_tool({"action": "inspect", "capability_id": CID})["python_code"] == BASE


def test_transport_interruption_never_rewrites_a_skill(hub, monkeypatch):
    regression(hub)
    monkeypatch.setattr(hub, "_run_isolated_capability", Mock(side_effect=OSError))
    proposer = Mock()
    assert check_skills(hub, proposer=proposer)["failed"] == 1
    proposer.assert_not_called()


def test_ordinary_update_cannot_bypass_validation(hub):
    regression(hub)
    res = hub.handle_capability_tool({
        "action": "create_or_update", "capability_id": CID, "python_code": BASE.replace("params['x']", "0"),
        "params_json": json.dumps({"x": 1}),
    })
    assert not res["ok"]
    assert hub.handle_capability_tool({"action": "inspect", "capability_id": CID})["python_code"] == BASE


def test_tie_learns_additional_case_and_reuses_original_code(hub):
    args = {"action": "create_or_update", "capability_id": CID, "python_code": BASE}
    for x in (2, 4):
        res = hub.handle_capability_tool({**args, "params_json": json.dumps({
            "x": x + 1, "_checks": [{"x": x, "_expect": {"absolute": x}}]})})
        assert res["output"]["absolute"] == x + 1
        args["python_code"] += "\n"
    assert res["status"] == "reused_existing"
    assert hub.handle_capability_tool({"action": "inspect", "capability_id": CID})["python_code"] == BASE
    assert check_skills(hub)["cases"] == 2


def test_model_busy_is_not_a_permanent_failure(hub):
    regression(hub)
    proposer = Mock(side_effect=[None, BASE.replace("params['x']", "abs(params['x'])")])
    assert check_skills(hub, proposer=proposer)["model_calls"] == 0
    assert check_skills(hub, proposer=proposer)["repaired"] == 1
    assert repeat(hub)["output"] == {"absolute": 17}
