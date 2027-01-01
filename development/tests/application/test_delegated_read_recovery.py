"""An admitted worker must use a real alternative after a failed source read."""

import asyncio
from types import SimpleNamespace

import pytest

from eva.adapters.connectors.delegated_completion import (
    catalog_after_failed_read, completed_tool_evidence, completion_capacity, failed_catalog_read_notice,
    recoverable_completion_context, recoverable_read_error, undispatched_native_status_refusal,
)
from eva.application.conversation import (
    ConversationActionCall as Call, ConversationReadAlreadyFailed,
    ConversationActionReceipt as Receipt, ConversationModelResult, ConversationModelUsage,
)
from eva.application.work_failure_notice import delivery_outcome
from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions

from tests.application.test_delegated_digital_runner import NOW, Model as FixtureModel, controlled_persistence, fixture


def failed(call):
    return Receipt(call, {
        "status": "failed", "recoverable_read_error": True,
        "proof": {"evidence": {"operation_kind": "read", "source": "mcp_gateway_read_error"}},
        "tool_error": "fixture-only diagnostics",
    })


@pytest.mark.parametrize("name, args", [
    ("discover_connector_tools", {"connector_id": "documents"}),
    ("manage_connected_services", {"action": "status"}),
])
def test_catalog_is_still_valid_for_inventory_but_not_for_failed_reads(name, args):
    catalog = Receipt(Call("list", name, args), {"status": "verified"})
    error = failed(Call("failed", "use_connector_tool", {"tool_id": "first"}))
    progress = Receipt(Call("plan", "save_work_progress", {}), {"status": "verified"})
    other = Receipt(Call("different", "use_connector_tool", {"tool_id": "other"}), {"status": "verified"})
    assert completed_tool_evidence([catalog])
    assert completed_tool_evidence((catalog,))
    assert not completed_tool_evidence(iter([catalog]))
    assert not completed_tool_evidence([error, catalog])
    assert not completed_tool_evidence([other, error, progress, catalog, progress])
    assert completed_tool_evidence([error, catalog, other])


def test_failed_alternative_distinguishes_prior_findings_from_catalog_and_progress():
    found = Receipt(Call("first", "use_connector_tool", {"tool_id": "original"}), {"status": "verified"})
    error = failed(Call("failed", "use_connector_tool", {"tool_id": "next"}))
    catalog = Receipt(Call("list", "discover_connector_tools", {"connector_id": "docs"}), {"status": "verified"})
    progress = Receipt(Call("plan", "save_work_progress", {}), {"status": "verified"})
    other = failed(Call("other", "use_connector_tool", {"tool_id": "alternative"}))
    path = [error, catalog, progress, other, progress]
    assert catalog_after_failed_read(path[:3])
    assert not catalog_after_failed_read(path)
    assert catalog_after_failed_read(path, include_failed_alternatives=True)
    without_result = failed_catalog_read_notice(path)
    with_result = failed_catalog_read_notice([found, *path])
    assert without_result and "deelresultaten" not in without_result
    assert with_result and "deelresultaten zijn bewaard" in with_result
    assert failed_catalog_read_notice([*path, found]) is None
    assert failed_catalog_read_notice([found, other]) is None


@pytest.mark.parametrize("source,status,expected", [
    ("mcp_gateway_read_error", "failed", True),
    ("mcp_gateway_read_error", "timed_out", False),
    ("home_assistant_inventory_read_error", "timed_out", False),
    ("home_assistant_api_read_error", "timed_out", True),
    ("public_research_source_read_error", "failed", False),
])
def test_read_context_requires_exact_evidence_without_counting_as_work(source, status, expected):
    receipt = failed(Call("failed", "use_connector_tool", {"tool_id": "first"}))
    receipt.output["status"] = status
    record = receipt.output["proof"]
    assert isinstance(record, dict)
    proof = record["evidence"]
    assert isinstance(proof, dict)
    proof["source"] = source
    assert recoverable_read_error(receipt) is expected
    assert recoverable_completion_context(receipt) is expected
    assert not undispatched_native_status_refusal(receipt)
    assert not completed_tool_evidence([receipt])
    proof["operation_kind"] = "effect"
    assert not recoverable_completion_context(receipt)
    proof["operation_kind"] = "read"
    receipt.output["recoverable_read_error"] = 1
    assert not recoverable_completion_context(receipt)


def test_refused_status_preserves_result_but_catalog_does_not_close_a_failed_read():
    result = Receipt(Call("first", "use_connector_tool", {"tool_id": "source"}), {"status": "verified"})
    refused = Receipt(Call("status", "manage_connected_services", {"action": "status"}), {
        "status": "failed", "recoverable_pre_dispatch_refusal": True,
        "proof": {"evidence": {"operation_kind": "read", "source": "native_connector_status_pre_dispatch_refusal",
                               "provider_execution": "not_started", "resume_binding": {"work_id": "task"}}},
    })
    catalog = Receipt(Call("list", "discover_connector_tools", {}), {"status": "verified"})
    assert undispatched_native_status_refusal(refused)
    assert not recoverable_read_error(refused)
    assert completed_tool_evidence([result, refused])
    assert not completed_tool_evidence([result, refused, catalog])
    assert not completed_tool_evidence([result, failed(result.call), refused])
    assert completed_tool_evidence([refused, catalog, result])


def test_completion_capacity_only_uses_latest_verified_progress_and_reserves_reply():
    remaining = {"model_runs": 6, "tool_calls": 5}

    def progress(status, state):
        return Receipt(Call("plan", "save_work_progress", {"steps": [{"state": state, "title": "private"}]}),
                       {"status": status})

    receipts = [progress("verified", "done"), progress("verified", "blocked"), progress("failed", "working")]
    assert completion_capacity(remaining, receipts, None) == ({}, "")
    data, guidance = completion_capacity(remaining, receipts, 2)
    assert data == {"completion": {"action_turns_before_reply": 1, "open_steps": 1, "blocked_steps": 1,
                                  "progress_update_needed": True, "spare_turns_after_check_and_progress": 0}}
    assert "Reserveer één actie" in guidance and "private" not in repr((data, guidance))
    assert completion_capacity(remaining, receipts, 0)[0]["completion"]["action_turns_before_reply"] == 0


@pytest.mark.parametrize("alternative", ["available", "absent", "catalog_again", "second_read_failed", "exhausted"])
def test_worker_uses_an_alternative_in_one_attempt_or_reports_a_real_blocker(alternative):
    second_failure = alternative in {"second_read_failed", "exhausted"}
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    saved = {}
    tools.pending = lambda turn, step_index: saved.get(step_index)
    dispatch = tools.execute

    def execute(turn, call, *, step_index):
        assert step_index not in saved
        receipt = dispatch(turn, call, step_index=step_index)
        unavailable = step_index == 0 or (step_index == 2 and second_failure)
        saved[step_index] = failed(call) if unavailable else receipt
        return saved[step_index]

    tools.execute = execute
    runs = []

    class Model(FixtureModel):
        def generate(self, *args, **kwargs):
            runs.append(kwargs)
            n = len(runs)
            call = None
            if n == 1:
                call = Call("read", "use_connector_tool", {"tool_id": "first"})
            elif n == 2:
                call = Call("find", "discover_connector_tools", {"connector_id": "documents"})
            elif n == 4:
                assert any("De gevraagde uitlezing mislukte" in line for line in kwargs["self_context"])
                if alternative == "available" or second_failure:
                    call = Call("other", "use_connector_tool", {"tool_id": "alternative"})
                elif alternative == "catalog_again":
                    call = Call("find-next", "discover_connector_tools", {"connector_id": "other"})
            assert n <= (6 if alternative == "second_read_failed" else 5)
            exhausted = n == 5 and alternative == "exhausted"
            text = "Result from the second source" if n == 5 and alternative == "available" else "Unsupported success"
            return ConversationModelResult(None if call else text, "controlled", call,
                usage=ConversationModelUsage.measured(
                    tool_calls=int(call is not None), output_tokens=10,
                    input_tokens=spec.grant.maximum_input_tokens + 1 if exhausted else 30))

    runner.model = Model()
    outcome = asyncio.run(runner.run(spec, call_id="call:read"))
    assert [s for _, _, s, _ in tools.calls] == list(range(len(saved)))
    assert outcome.usage.tool_calls == len(saved)
    assert outcome.retryable is False
    if alternative == "available":
        assert outcome.status == "succeeded", outcome
        assert outcome.result.output == "Result from the second source"
        assert len(tools.calls) == 3
    else:
        if second_failure:
            assert [saved[i].output["status"] for i in range(len(saved))] == ["failed", "verified", "failed"]
            assert saved[1].call.name == "discover_connector_tools"
            assert saved[2].call.arguments == {"tool_id": "alternative"}
        expected = "budget_exceeded" if alternative == "exhausted" else "incomplete_work"
        assert outcome.status == expected and outcome.result is None, outcome
        notice = delivery_outcome(SimpleNamespace(spec=spec, state="failed", title="Compare",
            error_code=outcome.status, stop_requested_at=None, failure_report=outcome.failure_report,
            updated_at=NOW))
        assert notice is not None
        assert "niet uitlezen" in notice.output
        assert "Unsupported success" not in notice.output and "fixture-only" not in notice.output


def test_identical_failed_call_rejected_before_provider_but_corrected_arguments_allowed():
    source, _, _, tools, _, _, _ = fixture()
    attempts = []

    def dispatch(turn, call, *, step_index):
        attempts.append(call.call_id)
        return failed(call) if len(attempts) == 1 else Receipt(call, {"status": "verified"})

    tools.execute = dispatch
    actions = BackgroundConnectorActions([tools], tools.action_names, lambda _: None, 2)
    first = Call("first", "use_connector_tool", {"tool_id": "source", "field": "old"})
    actions.execute_step(source, first, step_index=0)
    with pytest.raises(ConversationReadAlreadyFailed):
        actions.execute_step(source, Call("repeat", first.name, {"field": "old", "tool_id": "source"}), step_index=1)
    actions.execute_step(source, Call("corrected", first.name,
        {"field": "new", "tool_id": "source"}), step_index=1)
    assert attempts == ["first", "corrected"]
    assert actions.calls == 2



def test_invalid_stored_selection_cannot_turn_catalog_into_verified_source():
    from eva.adapters.postgres.connector_results import READER_PREFIX

    error = failed(Call("failed", "use_connector_tool", {"tool_id": "first"}))
    refused = Receipt(Call("invalid", "use_connector_tool", {"tool_id": READER_PREFIX + "source"}), {
        "status": "selection_invalid", "source": "stored_connector_result", "external_state_verified": False,
    })
    catalog = Receipt(Call("list", "discover_connector_tools", {}), {"status": "verified"})
    assert not completed_tool_evidence([error, refused, catalog])
    assert not completed_tool_evidence([refused, catalog])


@pytest.mark.parametrize("alternate", [True, False])
def test_duplicate_read_prompt_allows_different_source_or_final_explanation(tmp_path, alternate):
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel

    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    executed = []

    def execute(turn, call, *, step_index):
        assert step_index == len(executed)
        executed.append(call.call_id)
        return failed(call) if step_index == 0 else Receipt(call, {"status": "verified"})

    tools.execute = execute
    runs = []
    actual_model = PydanticConversationModel(auth_file=tmp_path / "unused")

    class Model(FixtureModel):
        def generate(self, *args, **kwargs):
            runs.append(kwargs)
            n = len(runs)
            call = None
            if n <= 2:
                call = Call(f"read-{n}", "use_connector_tool", {"tool_id": "first"})
            elif n == 3:
                rejected = kwargs["completed_action"]
                assert rejected.output["status"] == "read_already_failed"
                assert rejected.output["action_admitted"] is False
                assert len(kwargs["prior_actions"]) == 1
                prompt = actual_model._instructions(args[1], args[2], (), completed_action=rejected)
                assert "andere toegestane bron" in prompt
                assert "Meld concreet wat ontbreekt" in prompt
                assert "nu direct éénmaal opnieuw" not in prompt
                assert "again right now" not in str(rejected.output)
                if alternate:
                    call = Call("alternative", "use_connector_tool", {"tool_id": "alternative"})
            else:
                assert alternate and n == 4
            text = "Bron twee gecontroleerd." if alternate else "De gevraagde bron ontbreekt."
            return ConversationModelResult(None if call else text, "controlled", call,
                usage=ConversationModelUsage.measured(
                    tool_calls=int(call is not None), input_tokens=30, output_tokens=10))

    runner.model = Model()
    outcome = asyncio.run(runner.run(spec, call_id="call:read"))
    assert not outcome.retryable
    if alternate:
        assert outcome.status == "succeeded", outcome
        assert executed == ["read-1", "alternative"] and len(runs) == 4
    else:
        assert outcome.status == "incomplete_work", outcome
        assert "gevraagde bron ontbreekt" in outcome.failure_report
        assert executed == ["read-1"] and len(runs) == 3
