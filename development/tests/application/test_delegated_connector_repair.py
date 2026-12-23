"""One owner-authorized connector repair in the original digital work slot."""

import asyncio
import json

import pytest

from eva.adapters.connectors.mcp_gateway import McpGatewayToolAdapter
from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionReceipt as Receipt,
    ConversationConflict, ConversationModelResult, ConversationModelUsage,
)
from eva.providers.mcp_discovery import McpArgumentFieldsRejected, McpDiscoveryToolAdapter
from tests.application.test_delegated_digital_runner import (
    Model as FixtureModel, controlled_persistence, fixture,
)
from tests.connectors.test_mcp_discovery import ROWS, Registry, _request

ACTION = "use_connector_tool"


def call(identifier, arguments, tool="tool-effect"):
    return Call(identifier, ACTION, {"tool_id": tool, "arguments_json": json.dumps(arguments)})


def run_work(monkeypatch, retry, *, mode="missing"):
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    registry = Registry()
    adapter = McpDiscoveryToolAdapter(registry)
    prepared_slots, model_calls, effects, requests = [], [], [], []
    state = {}

    def transport(self, method, path, payload):
        requests.append(method)
        if method == "GET":
            return {"tools": ROWS, "nextCursor": None}
        params = payload["params"]
        args = params["arguments"]
        if params["name"] == "service.change":
            effects.append(args.copy())
            state[args["key"]] = args["value"]
        return {"jsonrpc": "2.0", "id": payload["id"],
                "result": {"structuredContent": {"value": state[args["key"]]}}}

    monkeypatch.setattr(McpGatewayToolAdapter, "_request_json", transport)
    dispatch = tools.execute

    def execute(turn, call, *, step_index):
        prepared_slots.append(step_index)
        prepared = asyncio.run(adapter.planner().prepare(turn, call))
        command = _request(prepared)
        dispatch(turn, call, step_index=step_index)
        result = asyncio.run(adapter.execute(command))
        if mode == "after_dispatch":
            raise ConversationConflict("arguments fields are invalid")
        if mode == "typed_after_dispatch":
            raise McpArgumentFieldsRejected("tool-effect", {"value"}, {"key": "board"})
        proof = asyncio.run(adapter.observe(command, result))
        assert proof.observed == prepared.expected_proof
        return Receipt(call, {"status": "verified", "result": "confirmed by readback"})

    tools.execute = execute

    class Model(FixtureModel):
        def generate(self, *args, **kwargs):
            last = kwargs.get("completed_action")
            model_calls.append(last)
            step = len(model_calls)
            proposed = None
            if step == 1:
                proposed = call("original", {"key": "board", "value": "original"})
            elif step == 2:
                malformed = {"key": "board", "secret_extra": "secret_value"}
                if mode == "extra":
                    malformed["value"] = "updated"
                if mode == "revoked":
                    registry.revoked = True
                proposed = call("invalid", malformed)
            elif step == 3:
                if mode == "revoked_at_repair":
                    registry.revoked = True
                proposed = retry
            assert step <= 4
            return ConversationModelResult(None if proposed else "Alles klaar.", "controlled", proposed,
                usage=ConversationModelUsage.measured(
                    tool_calls=int(proposed is not None), input_tokens=30, output_tokens=10))

    runner.model = Model()
    outcome = asyncio.run(runner.run(spec, call_id="call:repair"))
    return outcome, model_calls, prepared_slots, effects, requests


@pytest.mark.parametrize("mode", ["missing", "extra"])
def test_worker_repairs_same_tool_and_slot_once_with_earlier_effect_intact(monkeypatch, mode):
    corrected = call("correct", {"value": "updated", "key": "board"})
    outcome, attempts, slots, effects, _ = run_work(monkeypatch, corrected, mode=mode)
    assert outcome.status == "succeeded", outcome
    assert len(attempts) == 4 and slots == [0, 1, 1]
    assert effects == [{"key": "board", "value": "original"}, {"key": "board", "value": "updated"}]
    assert outcome.usage.tool_calls == 2
    rejection = attempts[2].output
    assert rejection["status"] == "invalid_input" and rejection["action_admitted"] is False
    assert "secret" not in repr(rejection) and "board" not in repr(rejection)
    assert "Exact keys: key, value" in rejection["reason"]
    if mode == "missing":
        assert rejection["invalid_fields"] == ["arguments_json.value"]


@pytest.mark.parametrize("retry", [
    None,
    call("again", {"key": "board", "unknown": "ignored"}),
    call("switch", {"key": "board"}, "tool-read"),
    call("repeat", {"value": "original", "key": "board"}),
    call("retarget", {"key": "different", "value": "updated"}),
    Call("discover", "discover_connector_tools", {}),
])
def test_bad_repair_cannot_repeat_an_effect_or_succeed_on_earlier_results(monkeypatch, retry):
    outcome, attempts, slots, effects, _ = run_work(monkeypatch, retry)
    assert outcome.status == "incomplete_work" and outcome.result is None
    assert outcome.retryable is False and "Alles klaar" not in (outcome.failure_report or "")
    assert len(attempts) == 3 and slots == [0, 1]
    assert effects == [{"key": "board", "value": "original"}]


@pytest.mark.parametrize("mode", ["revoked", "after_dispatch", "typed_after_dispatch"])
def test_authority_or_post_dispatch_conflicts_never_get_a_repair(monkeypatch, mode):
    outcome, attempts, _, effects, _ = run_work(monkeypatch, None, mode=mode)
    assert outcome.status == "internal_error" and outcome.result is None
    assert len(attempts) == (2 if mode == "revoked" else 1)
    assert len(effects) == 1


def test_authority_is_rechecked_before_corrected_call(monkeypatch):
    corrected = call("correct", {"key": "board", "value": "updated"})
    outcome, attempts, slots, effects, _ = run_work(monkeypatch, corrected, mode="revoked_at_repair")
    assert outcome.status == "internal_error" and outcome.result is None
    assert len(attempts) == 3 and slots == [0, 1, 1]
    assert len(effects) == 1


def test_correction_excludes_new_optional_values_and_changes_to_retained_arguments():
    rejection = McpArgumentFieldsRejected("tool-effect", {"value"}, {"key": {"id": 1}})
    assert rejection.accepts(call("ok", {"key": {"id": 1}, "value": "after"}), [])
    assert not rejection.accepts(call("changed", {"key": {"id": True}, "value": "after"}), [])
    assert not rejection.accepts(call("new", {"key": {"id": 1}, "value": "after", "optional": 1}), [])


def test_missing_fields_at_last_call_never_extend_the_existing_grant():
    from eva.application.background_execution import BackgroundExecutionScope, background_execution
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions

    source, _, _, tools, _, _, _ = fixture()
    planner = McpDiscoveryToolAdapter(Registry()).planner()

    def attempt(turn, call, *, step_index):
        asyncio.run(planner.prepare(turn, call))
        pytest.fail("invalid inputs passed preparation")

    tools.execute = attempt
    actions = BackgroundConnectorActions((tools,), (ACTION,), lambda t: None, 1)
    with background_execution(BackgroundExecutionScope(source, "test")):
        with pytest.raises(ConversationConflict, match="no remaining calls"):
            actions.execute(source, call("malformed", {"key": "board"}))
    assert actions.calls == 1 and not actions.receipts and actions.connector_repair is None
