"""Edge cases for measured work and connector admission."""
from hashlib import sha256

import pytest

from eva.application.task_runtime import engine


def test_repeated_incident_preserves_identity_across_whitespace():
    native = engine()
    clean, key = native.evolution_error("capability:a", "  één \n keer  ")
    assert (clean, key) == ("één keer", sha256("capability:a:één keer".encode()).hexdigest()[:16])
    doc, _ = native.evolution_state(None, lambda: "now")
    for stamp in ("first", "second"):
        native.evolution_incident(doc, "capability:a", clean, key, {}, stamp)
    incident, = doc["incidents"]
    assert incident["occurrences"] == 2
    assert incident["last_seen_at"] == "second"


def test_invalid_observation_cannot_match_expected_null():
    native = engine()
    case = {"id": "test", "expected_baseline": None}
    output = {"exit_code": 0, "elapsed_ms": 5001, "stdout": "{"}
    row = native.dependency_result(case, output, "core", "baseline", 0, False)
    assert row["passed"] is False
    assert row["elapsed_seconds_decimal"] == "5.001"
    with pytest.raises(ValueError, match="observation incomplete"):
        native.dependency_result(case, output, "core", "baseline", None, True)
    output["stdout"] = "null"
    assert native.dependency_result(case, output, "core", "baseline", 0, False)["passed"] is True


def test_ledger_rejects_replay_and_unknown_costs():
    ledger = engine().work_ledger
    registration = "a" * 64
    usage = {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5}
    rows = [{"request_id": "r", "usage": usage}]
    value = {"registration_sha256": registration, "requests": rows, "tools": []}
    assert ledger(value, registration, False)["input_tokens"] == 2
    rows.append(rows[0])
    with pytest.raises(ValueError, match="identity differs"):
        ledger(value, registration, True)
    rows[-1] = {"request_id": "s"}
    with pytest.raises(ValueError, match="unmeasured"):
        ledger(value, registration, False)
    assert ledger(value, registration, True)["unknown_attempts"] == 1
    rows.append({"request_id": "t"})
    with pytest.raises(ValueError, match="unfinished"):
        ledger(value, registration, True)


def test_wrong_mcp_receipt_id_rejected_before_output():
    result = {"jsonrpc": "2.0", "id": "other", "result": {"structuredContent": {"ok": True}}}
    with pytest.raises(RuntimeError, match="invalid RPC envelope"):
        engine().mcp_result(result, "expected", True, ValueError)


def test_final_stage_reserves_future_attempts_and_keeps_config_unchanged():
    limits = {"total_provider_attempts": 10, "total_tool_calls": 5, "total_tokens": 40}
    config = {
        "producer": {"settings": {"limits": limits}},
        "shared_budget": {
            "provider_attempts": 10, "final_attempts": 3, "later_attempts": 2,
            "physical_tools": 5, "input_tokens": 30, "output_tokens": 10,
        },
    }
    usage = {
        "independent_final": {"provider_attempts": 0},
        "total": {"provider_attempts": 6, "physical_tools": 2, "input_tokens": 9, "output_tokens": 1},
    }
    assert engine().work_final_limits(config, usage) == {
        "total_provider_attempts": 2, "total_tool_calls": 3, "total_tokens": 30,
    }
    assert limits["total_provider_attempts"] == 10
    usage["total"]["provider_attempts"] = 8
    with pytest.raises(ValueError, match="resources exhausted"):
        engine().work_final_limits(config, usage)
