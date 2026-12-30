"""Independent final assessment must not leak scorer text or renew a spent budget."""
from types import SimpleNamespace

import pytest

from eva.application.task_runtime import engine
from eva.operations.component_final_assessment import public_decision
from eva.operations.component_native_work_producer import ComponentWorkProductionError


def test_private_metrics_are_filtered_and_decimal_ties_are_exact():
    package = {"baseline_sha256": "a" * 64, "candidate_sha256": "b" * 64}
    report = {
        "decision": "reject",
        "case_count": True,
        "context_bytes": {"baseline": True, "candidate": 15, "private": "secret"},
        "median_seconds": {"baseline": 0.0000025, "candidate": 0.0000035},
        "binding": {"runner_sha256": "c" * 64, "dataset_sha256": "D" * 64, "path": "secret"},
    }
    value = public_decision(report, package)
    assert "case_count" not in value and "secret" not in repr(value)
    assert value["context_bytes"] == {"candidate": 15}
    assert value["median_microseconds"] == {"baseline": 2, "candidate": 4}
    assert value["binding"] == {"runner_sha256": "c" * 64}


def test_waiting_answer_never_restarts_the_isolated_round():
    job = {"state": "awaiting_independent_answer_assessment"}
    engine().assessment_advance(job, "waiting", None)
    assert job["state"] == "awaiting_independent_answer_assessment"
    engine().assessment_advance(job, "ready", None)
    assert job["state"] == "answer_assessing"
    engine().assessment_advance(job, "cancelled", {"decision": "accept", "public": {}})
    assert job["state"] == "cancelled"


def test_overrun_keeps_the_receipt_and_blocks_a_second_completion():
    rules = engine()
    error = ComponentWorkProductionError
    request = {"request_id": "first", "identity": {}, "usage": None}
    state = {"requests": [request], "tools": [], "cleanup_reservations": []}
    policy = {"total_tokens": 2, "total_tool_calls": 1, "total_provider_attempts": 2}
    usage = rules.assessment_usage(SimpleNamespace(input_tokens=2, output_tokens=1, total_tokens=3), error)
    assert rules.assessment_complete(state, policy, "first", usage, ("a", "a"), error)
    assert request["usage"] == usage and len(state["tools"]) == 1
    with pytest.raises(error, match="duplicate"):
        rules.assessment_complete(state, policy, "first", usage, (), error)
    with pytest.raises(error, match="overrun"):
        rules.assessment_rankable(state, policy, error)
