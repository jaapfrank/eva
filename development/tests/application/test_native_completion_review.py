"""One attempt owns its model counters. Replayed receipts may change in place."""
from types import SimpleNamespace

import pytest

from eva.adapters.connectors.delegated_completion import (
    completed_tool_evidence, recoverable_completion_context, recoverable_read_error,
)
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationModelUsage
from eva.application.task_runtime import engine
from eva.bootstrap.delegated_digital_runner import _DigitalBudgetExceeded


def limits():
    return SimpleNamespace(maximum_completed_model_responses=3, maximum_model_runs=5,
                           maximum_input_tokens=80, maximum_output_tokens=40,
                           maximum_total_tokens=90, maximum_tool_calls=4)


def usage(attempts, inputs, outputs):
    return ConversationModelUsage.measured(model_attempts=attempts, tool_calls=0,
                                           input_tokens=inputs, output_tokens=outputs)


@pytest.mark.parametrize("actual", [usage(3, 10, 5), usage(2, 60, 30)])
def test_exact_grant_can_finish_without_an_extra_model_request(actual):
    grant = limits()
    actions = SimpleNamespace(calls=0, dispatches=0)
    native = engine()
    assert native.delegation_limits(grant, actual, False) is None
    with pytest.raises(_DigitalBudgetExceeded):
        native.delegation_limits(grant, actual, True)
    for reason in ("continue", "rejection", "website"):
        with pytest.raises(_DigitalBudgetExceeded):
            native.delegation_continuation_budget(grant, actual, actions, reason)
    assert not native.delegation_continuation_budget(grant, actual, actions, "blocked")


def test_combined_allowance_limits_output_but_allows_the_last_response():
    grant = limits()
    actual = usage(2, 59, 30)
    assert engine().delegation_limits(grant, actual, True) == 1
    actions = SimpleNamespace(calls=0, dispatches=0)
    assert engine().delegation_continuation_budget(grant, actual, actions, "website")


def test_replayed_slot_replaces_package_status_without_reusing_a_review():
    action = ConversationActionCall("id", "get_delegated_work", {})

    def receipt(state):
        return ConversationActionReceipt(action, {"status": "verified", "operation_result": {
            "contract": "EvaOwnedPackageHandoff/v1", "review_id": "original", "state": state}})

    rows = [receipt("application_requested")]
    assert engine().completion_review(rows, False)[1]
    rows[0] = receipt("installed")
    assert not engine().completion_review(rows, False)[1]
    assert not completed_tool_evidence(rows)


def test_failed_research_cannot_recover_from_a_truthy_integer_instead_of_proof():
    action = ConversationActionCall("id", "research_current_options", {})
    for completed, expected in ((True, True), (1, False), (False, False)):
        receipt = ConversationActionReceipt(action, {
            "status": "failed", "recoverable_read_error": True, "proof": {"evidence": {
                "source": "public_research_source_read_error", "operation_kind": "read",
                "provider_completed": completed}}})
        assert recoverable_read_error(receipt) is expected
        assert recoverable_completion_context(receipt) is expected
        assert not completed_tool_evidence([receipt])
