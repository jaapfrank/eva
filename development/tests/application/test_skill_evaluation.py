"""AIDE² candidates use only synthetic, local inputs and retained assertions."""
import hashlib
import json
from unittest.mock import Mock

import pytest

from eva.operations.mcp_plugins.atelier_and_missions import AtelierMissionsMixin
from eva.operations.mcp_plugins.common import read_private_json, write_private_json
from eva.operations.mcp_plugins.ops_sandbox_tools import OpsSandboxMixin
from eva.operations.mcp_plugins.skill_evaluation import check_regressions


CID = "fixture"
BASE = "def run_capability(ctx, params):\n    return {'v': params['x']}"
CASE = {"x": 1, "_expect": {"v": 1}}


@pytest.fixture(autouse=True)
def local_tests(monkeypatch):
    monkeypatch.delenv("EVA_PROCEDURE_EXECUTION_CLIENT_FILE", raising=False)


class FixtureHub(AtelierMissionsMixin, OpsSandboxMixin):
    def __init__(self, path):
        self.capabilities_dir = self.capability_state_dir = path
        self.aide2 = Mock()
        self.aide2.record_aide2_node.return_value = {"node": "fake"}
        self._sync_unified_skills_index = Mock()
        self.path = path / f"{CID}.json"

    def run(self, code, tests, apply=True):
        return self.handle_aide2_tool({
            "actie": "evolueer_vaardigheid", "doel_pad_of_id": CID, "nieuwe_code_of_json": code,
            "test_cases_of_pytest": json.dumps(tests), "pas_direct_toe": apply,
        })


@pytest.mark.parametrize("invalid", [
    None, {}, [], [None], {"_expect": {}}, {"_expect": []}, {"_expect": None}, {"_expect": 1},
    {"_expect_keys": []}, {"_expect_keys": [""]}, {"_expect_keys": [1]}, {"_expect_keys": "v"},
    {"_expect_keys": ["v", "v"]}, {**CASE, "_expect_keys": ["v"]}, [CASE, {"x": 2}],
    {**CASE, "token": "test"}, {**CASE, "mail": "test"}, {**CASE, "param": "nobody@example.invalid"},
    {**CASE, "data": {"api_key": "test"}}, {**CASE, "day": "2025-02-29"},
    [{**CASE, "x": i} for i in range(13)],
])
def test_bad_or_private_cases_never_reach_runner(tmp_path, invalid):
    hub = FixtureHub(tmp_path)
    hub._run_isolated_capability = Mock()
    assert not hub.run(BASE, invalid)["ok"]
    hub._run_isolated_capability.assert_not_called()
    hub.aide2.record_aide2_node.assert_not_called()
    assert not hub.path.exists()


@pytest.mark.parametrize("actual", [
    {"v": True}, {"v": 1, "extra": 0}, {"v": 0}, {"v": 1, "ok": False}, {"error": "failed"},
    {"success": False}, {"v": 1, "fout": "test"}, {"v": 1, "status": "failed"},
])
def test_no_false_success(tmp_path, actual):
    hub = FixtureHub(tmp_path)
    hub._run_isolated_capability = Mock(return_value=actual)
    expect = {"_expect_keys": ["v"]} if any(k in actual for k in ("ok", "fout", "status")) else CASE
    result = hub.run(BASE, expect)
    assert not result["ok"] and not result["promoted"] and not hub.path.exists()
    assert result["passed_cases"] == 0


def test_regression_heartbeat_is_read_only_and_strips_assertions(tmp_path):
    hub = FixtureHub(tmp_path)
    hub._run_isolated_capability = Mock(return_value={"fout": "test"})
    result = check_regressions(hub, cid=CID, code=BASE,
                               cases=[{"day": "2024-02-29", "_expect": {"fout": "test"}}])
    assert result["ok"] and result["score"] == 1
    hub._run_isolated_capability.assert_called_once_with(
        capability_id=CID, service_id="", source_code=BASE, params={"day": "2024-02-29"}, evaluation_only=True)
    assert not check_regressions(hub, cid=CID, code=BASE, cases=[])["ok"]
    assert not list(tmp_path.iterdir())


def test_no_services_or_context_even_under_alias(tmp_path):
    hub = FixtureHub(tmp_path)
    hub._run_isolated_capability = Mock(return_value={"v": 1})
    source = "def run_capability(other, params):\n    alias = other\n    return alias.set_state(params)"
    assert not hub.run(source, CASE)["ok"]
    write_private_json(hub.path, {"capability_id": CID, "python_code": BASE, "service_id": "private",
                                  "code_sha256": hashlib.sha256(BASE.encode()).hexdigest()})
    assert not hub.run(BASE, CASE)["ok"]
    hub._run_isolated_capability.assert_not_called()


def test_only_gain_on_same_suite_updates_record(tmp_path):
    hub = FixtureHub(tmp_path)
    assert hub.run(BASE, CASE)["promoted"]
    saved = read_private_json(hub.path, {})
    assert saved["regression_cases"] == [CASE]
    saved.update(title="Rekenen", extra_metadata={"version": 1})
    write_private_json(hub.path, saved)
    tie = hub.run(BASE + "\n", CASE)
    assert tie["ok"] and not tie["promoted"] and tie["previous_score"] == tie["score"] == 1
    case2 = {"x": -2, "_expect": {"v": 2}}
    wrong = BASE.replace("params['x']", "2")
    failed = hub.run(wrong, case2)
    assert failed["total_cases"] == 2 and failed["passed_cases"] == 1 and not failed["installed"]
    better = BASE.replace("params['x']", "abs(params['x'])")
    assert not hub.run(better, case2, apply=False)["promoted"]
    assert read_private_json(hub.path, {}) == saved
    improved = hub.run(json.dumps([wrong, better]), case2)
    assert improved["installed"] and improved["previous_score"] == 0.5
    current = read_private_json(hub.path, {})
    assert current["regression_cases"] == [CASE, case2] and current["python_code"] == better
    assert current["title"] == saved["title"] and current["extra_metadata"] == saved["extra_metadata"]
    assert hub.aide2.record_aide2_node.call_args.kwargs["metrics"]["suite_sha256"] == improved["suite_sha256"]


def test_smoke_limited_to_first_version(tmp_path):
    hub = FixtureHub(tmp_path)
    assert hub.run(BASE, {"x": 1})["smoke_only"]
    assert read_private_json(hub.path, {})["regression_cases"] == []
    assert not hub.run(BASE + "\n", {"x": 1})["ok"]


def test_interrupted_reference_cannot_fabricate_an_improvement(tmp_path):
    hub = FixtureHub(tmp_path)
    hub._run_isolated_capability = Mock(return_value={"v": 1})
    assert hub.run(BASE, CASE)["installed"]
    before = hub.path.read_bytes()
    hub._run_isolated_capability = Mock(side_effect=[TimeoutError(), {"v": 1}])
    result = hub.run(BASE + "\n", CASE)
    assert not result["ok"] and not result["promoted"]
    assert hub.path.read_bytes() == before and hub._run_isolated_capability.call_count == 1


def test_changed_record_cannot_be_overwritten(tmp_path):
    hub = FixtureHub(tmp_path)

    def update(**kwargs):
        write_private_json(hub.path, {"changed": True})
        return {"v": 1}

    hub._run_isolated_capability = Mock(side_effect=update)
    assert not hub.run(BASE, CASE)["installed"]
    assert read_private_json(hub.path, {}) == {"changed": True}


def test_cancelled_evaluation_never_runs_next_case_or_installs(tmp_path):
    from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope

    hub = FixtureHub(tmp_path)
    signal = CancellationSignal()

    def cancel(**kwargs):
        signal.cancel()
        return {"v": 1}

    hub._run_isolated_capability = Mock(side_effect=cancel)
    with cancellation_scope(signal), pytest.raises(WorkInterrupted):
        hub.run(BASE, [CASE, {"x": 2, "_expect": {"v": 2}}])
    assert not hub.path.exists() and hub._run_isolated_capability.call_count == 1
    hub.aide2.record_aide2_node.assert_not_called()


def test_json_numbers_respect_roundoff_but_not_booleans_or_real_mistakes():
    from eva.operations.mcp_plugins.skill_evaluation import _matches
    case = {"_expect": {"rows": [1, {"litres": 0.3}]}}
    assert _matches({"rows": [1.0, {"litres": 0.1 + 0.2}]}, case)
    assert not _matches({"rows": [True, {"litres": 0.3}]}, case)
    assert not _matches({"rows": [1, {"litres": 0.30001}]}, case)
    assert not _matches({"rows": [1, {"litres": 0.3, "other": 1}]}, case)


@pytest.mark.parametrize("checks", [
    [], [CASE], [CASE, CASE], [CASE, {**CASE, "x": 1.0}],
    [CASE, {"x": 2, "_expect_keys": ["v"]}],
    [CASE, {"x": 2, "_expect": {"v": 2}, "private": "abc"}],
])
def test_autonomous_build_requires_two_distinct_exact_synthetic_inputs(tmp_path, checks):
    hub = FixtureHub(tmp_path)
    hub._run_isolated_capability = Mock()
    result = hub.handle_capability_tool({"action": "create_or_update", "capability_id": CID,
        "params_json": json.dumps({"x": 125, "_checks": checks}), "python_code": BASE}, autonomous=True)
    assert result["status"] == "checks_required" and not result["ok"]
    hub._run_isolated_capability.assert_not_called()
    assert not hub.path.exists()


@pytest.mark.parametrize("actual,expected_calls", [(1, 2), (125, 3)])
def test_autonomous_execution_uses_current_input_once_and_does_not_store_it(tmp_path, actual, expected_calls):
    hub = FixtureHub(tmp_path)
    calls = []

    def calculate(**kwargs):
        assert kwargs["evaluation_only"] and not kwargs["service_id"]
        calls.append(kwargs["params"])
        return {"v": kwargs["params"]["x"]}

    hub._run_isolated_capability = Mock(side_effect=calculate)
    checks = [CASE, {"x": 2, "_expect": {"v": 2}}]
    result = hub.handle_capability_tool({"action": "create_or_update", "capability_id": CID,
        "params_json": json.dumps({"x": actual, "_checks": checks}), "python_code": BASE}, autonomous=True)
    assert result["verified"] and result["output"] == {"v": actual}
    assert result["passed_cases"] == result["total_cases"] == 2
    assert len(result["suite_sha256"]) == len(result["code_sha256"]) == 64
    assert len(calls) == expected_calls and calls.count({"x": actual}) == 1
    assert read_private_json(hub.path, {})["regression_cases"] == checks
    assert '"x":125' not in hub.path.read_text()


def test_stale_pending_set_never_overwrites_a_new_counterexample(tmp_path):
    hub = FixtureHub(tmp_path)
    hub.aide2.pending_skill_checks.return_value = {}
    assert hub.run(BASE, CASE)["installed"]
    stored = read_private_json(hub.path, {})

    def update(**kwargs):
        hub.aide2.pending_skill_checks.return_value = {
            CID: {"sha256": stored["code_sha256"], "cases": [{"x": -5, "_expect": {"v": 5}}]}}
        return {"v": abs(kwargs["params"]["x"]) if "abs" in kwargs["source_code"] else kwargs["params"]["x"]}

    hub._run_isolated_capability = Mock(side_effect=update)
    result = hub.run(BASE.replace("params['x']", "abs(params['x'])"), {"x": -2, "_expect": {"v": 2}})
    assert not result["installed"] and read_private_json(hub.path, {}) == stored
    hub.aide2.clear_skill_check.assert_not_called()
