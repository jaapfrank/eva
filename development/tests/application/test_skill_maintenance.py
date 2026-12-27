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


def gateway(hub, code, inputs=(2, 3), *, x=919191):
    from eva.operations.appliance_mcp_gateway import dispatch_hub_tool

    params: dict[str, object] = {"x": x}
    if inputs:
        params["_checks"] = [{"x": n, "_expect": {"absolute": abs(n)}} for n in inputs]
    return dispatch_hub_tool(hub, "build_and_run_capability", {
        "action": "create_or_update", "capability_id": CID, "title": "Magnitude",
        "python_code": code, "params_json": json.dumps(params),
    })


ABSOLUTE = BASE.replace("params['x']", "abs(params['x'])")


def test_gateway_cannot_publish_untested_or_external_skills(hub, monkeypatch):
    from eva.operations.appliance_mcp_gateway import dispatch_hub_tool

    runner = Mock()
    monkeypatch.setattr(hub, "_run_isolated_capability", runner)
    assert gateway(hub, BASE, ())["status"] == "checks_required"
    assert gateway(hub, "def run_capability(ctx, params): return ctx.get_state()")["ok"] is False
    result = dispatch_hub_tool(hub, "aide2_zelfontwikkeling_en_herstel", {
        "actie": "evolueer_vaardigheid", "doel_pad_of_id": CID, "nieuwe_code_of_json": BASE,
        "test_cases_of_pytest": json.dumps([{"x": v, "_expect": {"absolute": v}} for v in (1, 2)]),
        "pas_direct_toe": True,
    })
    assert not result["ok"] and result["status"] == "checks_required"
    runner.assert_not_called()
    assert not hub.list_capabilities()


@pytest.mark.parametrize("existing", [False, True])
def test_failed_actual_calculation_cannot_promote_or_displace_prior_source(hub, existing):
    if existing:
        assert gateway(hub, BASE)["ok"]
    path = hub.capabilities_dir / (CID + ".json")
    before = path.read_bytes() if existing else None
    broken = ABSOLUTE.replace("abs(params['x'])", "1/0 if params['x'] == 99 else abs(params['x'])")
    result = gateway(hub, broken, (-2, -3), x=99)
    assert not result["ok"] and result["status"] == "execution_failed" and result["retry_safe"]
    assert path.read_bytes() == before if existing else not path.exists()
    if existing:
        assert CID in hub.aide2.pending_skill_checks()
    assert gateway(hub, ABSOLUTE, (-2, -3), x=99)["output"] == {"absolute": 99}


def test_verified_existing_version_can_fulfil_request_after_bad_candidate(hub):
    created = gateway(hub, ABSOLUTE)
    result = gateway(hub, BASE, (-1, -3), x=-704)
    assert result["ok"] and result["status"] == "reused_existing" and result["verified"]
    assert result["code_sha256"] == created["code_sha256"] and result["total_cases"] == 4
    assert result["output"] == {"absolute": 704}


def test_pending_counterexample_blocks_reuse_and_survives_partial_repairs(hub, tmp_path):
    from eva.operations.mcp_plugins.skill_maintenance import search_skills

    regression(hub)
    reopened = UniversalIntegrationHub(tmp_path)
    assert repeat(reopened)["status"] == "pending_checks"
    assert not search_skills(reopened.capabilities_dir, CID)
    # This version handles negative 8 but ignores the unresolved negative 4.
    partial = ABSOLUTE.replace("abs(params['x'])", "8 if params['x'] == -8 else params['x']")
    failed = gateway(reopened, partial, (-8, 3))
    assert not failed["ok"] and failed["status"] == "verification_failed"
    pending = reopened.aide2.pending_skill_checks()[CID]["cases"]
    assert {case["x"] for case in pending} == {0, 2, 3, -4, -8}
    fixed = gateway(reopened, ABSOLUTE, (2, 3))
    assert fixed["verified"] and fixed["passed_cases"] == 5
    assert not reopened.aide2.pending_skill_checks()
    assert search_skills(reopened.capabilities_dir, CID)
    assert repeat(reopened)["output"] == {"absolute": 17}


def test_manual_smoke_record_is_not_an_autonomous_skill(hub):
    from eva.operations.appliance_mcp_gateway import dispatch_hub_tool
    from eva.operations.mcp_plugins.skill_maintenance import search_skills

    legacy = hub.handle_capability_tool({"action": "create_or_update", "capability_id": CID,
                                         "python_code": BASE, "params_json": '{"x": 1}'})
    assert legacy["ok"]
    assert not search_skills(hub.capabilities_dir, CID)
    result = dispatch_hub_tool(hub, "build_and_run_capability",
                               {"action": "run", "capability_id": CID, "params_json": '{"x": 87}'})
    assert result["status"] == "checks_required"


@pytest.mark.parametrize("stage", ["first_case", "current_input", "previous", "candidate", "stored"])
def test_interrupted_executor_never_implies_a_bad_algorithm(hub, monkeypatch, stage):
    existing = stage in {"previous", "candidate", "stored"}
    if existing:
        assert gateway(hub, BASE)["ok"]
    path = hub.capabilities_dir / (CID + ".json")
    before = path.read_bytes() if existing else None
    original = hub._run_isolated_capability

    def interrupt(**kwargs):
        if ((stage == "candidate" and kwargs["source_code"] == BASE)
                or (stage == "current_input" and kwargs["params"]["x"] != 919191)):
            return original(**kwargs)
        raise OSError("Temporary outage")

    monkeypatch.setattr(hub, "_run_isolated_capability", interrupt)
    result = repeat(hub) if stage == "stored" else gateway(hub, ABSOLUTE, (-2, -3))
    assert not result["ok"] and result["status"] == "executor_unavailable"
    assert result["interrupted"] and result["retry_safe"] is False
    assert path.read_bytes() == before if existing else not path.exists()
    assert not hub.aide2.pending_skill_checks()


def test_cancel_after_pure_run_prevents_success_registration(hub, monkeypatch):
    from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope

    assert gateway(hub, ABSOLUTE)["ok"]
    path = hub.capabilities_dir / (CID + ".json")
    before = path.read_bytes()
    signal = CancellationSignal()

    def cancel(**kwargs):
        signal.cancel()
        return {"absolute": 17}

    monkeypatch.setattr(hub, "_run_isolated_capability", cancel)
    with cancellation_scope(signal), pytest.raises(WorkInterrupted):
        repeat(hub)
    assert path.read_bytes() == before


def test_gateway_catalog_reports_outstanding_checks_and_recovery(hub):
    from eva.operations.appliance_mcp_gateway import dispatch_hub_tool

    def listed(query=""):
        return dispatch_hub_tool(hub, "build_and_run_capability", {
            "action": "list", "params_json": json.dumps({"query": query}),
        })["capabilities"]

    regression(hub)
    assert listed()[0]["verified"] is False
    assert not listed(CID)
    assert gateway(hub, ABSOLUTE)["verified"]
    assert listed()[0]["verified"] is True and listed(CID)[0]["verified"] is True


@pytest.mark.parametrize("params", ['{"x":1,"x":2}', '[]', '{"x":NaN}'])
def test_invalid_current_input_cannot_run_with_default_values(hub, monkeypatch, params):
    from eva.operations.appliance_mcp_gateway import dispatch_hub_tool

    assert gateway(hub, ABSOLUTE)["verified"]
    runner = Mock()
    monkeypatch.setattr(hub, "_run_isolated_capability", runner)
    response = dispatch_hub_tool(hub, "build_and_run_capability",
                                 {"action": "run", "capability_id": CID, "params_json": params})
    assert not response["ok"] and response["status"] == "invalid_input"
    runner.assert_not_called()



def test_manual_state_counter_runs_only_as_an_existing_local_tool(hub, monkeypatch):
    from eva.operations.appliance_mcp_gateway import dispatch_hub_tool
    from eva.operations.mcp_plugins.skill_contract import local_state_only

    code = ("def run_capability(ctx, params):\n"
            "    n = ctx.get_state().get('n', 0) + 1\n"
            "    ctx.set_state({'n': n})\n"
            "    return {'value': n / params['divisor']}")
    task = {"action": "create_or_update", "capability_id": CID, "service_id": "",
            "python_code": code, "params_json": '{"divisor": 1}'}
    assert not dispatch_hub_tool(hub, "build_and_run_capability", task)["ok"]
    assert hub.handle_capability_tool(task)["test_output"] == {"value": 1}
    assert hub.list_capabilities(autonomous=True)[0]["verified"] is False
    run = {**task, "action": "run", "python_code": ""}
    result = dispatch_hub_tool(hub, "build_and_run_capability", run)
    assert result["output"] == {"value": 2}
    failed = dispatch_hub_tool(hub, "build_and_run_capability", {**run, "params_json": '{"divisor": 0}'})
    assert not failed["ok"] and failed["retry_safe"] is False
    record = json.loads((hub.capabilities_dir / (CID + ".json")).read_text())
    assert record["successful_uses"] == 1 and local_state_only(record)
    assert not local_state_only({**record, "service_id": "unrelated"})
    assert not local_state_only({**record, "python_code": code.replace("ctx.get_state()", "other(ctx)")})
    outbound = code.replace("ctx.get_state()", "ctx.http_json(path='https://invalid.example.org/')")
    assert not local_state_only({**record, "python_code": outbound})
    network = Mock(side_effect=AssertionError("unexpected network"))
    monkeypatch.setattr(hub, "_http_request", network)
    with pytest.raises(PermissionError):
        hub._run_isolated_capability(capability_id=CID, service_id="", source_code=outbound,
                                     params={"divisor": 1}, state_only=True)
    network.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"uses": None}, {"failed": True}, {"cases": "0"}, {"uses": -1},
    {"uses": 2**53}, {"checked": 1}, {"passed": 1}, {"untested": 1},
    {"repaired": 1}, {"skills": 1}, {"failed": 1},
    {"skills": 1, "untested": 1, "cases": 2, "passed": 2},
    {"skills": 1, "untested": 1, "model_calls": 1},
])
def test_unmeasured_skills_are_not_presented_as_zero_after_reopening(hub, tmp_path, changes):
    initial = check_skills(hub)
    assert owner_report(hub.mp_dir) == initial and initial["uses"] == 0
    partial = {**initial, **changes, "detail": "CANARY"}
    if changes.get("uses", 1) is None:
        del partial["uses"]
    hub.aide2.record_skill_check(partial)
    reopened = UniversalIntegrationHub(tmp_path)
    assert owner_report(reopened.mp_dir) == {"checked_at": initial["checked_at"]}
    assert not schedule_check(reopened, datetime.now(UTC))


@pytest.mark.parametrize("stamp", ["CANARY", None, True, ["CANARY"], "2099-12-31T12:00:00Z"])
def test_owner_report_exposes_no_free_text_as_measurement_time(hub, stamp):
    initial = check_skills(hub)
    hub.aide2.record_skill_check({**initial, "checked_at": stamp})
    assert owner_report(hub.mp_dir) == {}
    now = datetime.now(UTC)
    assert not schedule_check(hub, now)
    hub.aide2.record_skill_check(initial)
    assert not schedule_check(hub, datetime.now(UTC))


def test_precheck_failure_is_not_an_untested_or_passing_skill(hub):
    report = check_skills(hub)
    report.update(skills=3, checked=1, cases=2, passed=1, failed=2, untested=1)
    hub.aide2.record_skill_check(report)
    assert owner_report(hub.mp_dir) == report
