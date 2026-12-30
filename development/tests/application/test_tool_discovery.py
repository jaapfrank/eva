"""Synthetic worker and MCP catalog tests. No providers, archive access, or model traffic."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest
from tests.application.test_delegated_digital_runner import (
    Model as FixtureModel,
)
from tests.application.test_delegated_digital_runner import (
    _budget_spec,
    controlled_persistence,
    fixture,
)

from eva.adapters.connectors.delegated_completion import completed_tool_evidence
from eva.application.conversation import (
    ConversationActionCall as Call,
)
from eva.application.conversation import (
    ConversationActionReceipt as Receipt,
)
from eva.application.conversation import (
    ConversationModelResult,
    ConversationModelUsage,
)
from eva.application.tool_discovery import (
    DISCOVERY_GUIDANCE,
    DISCOVERY_INCOMPLETE,
    INVENTORY_MARKER,
    catalog_receipt,
    discovery_only,
    inventory_answer,
)

pytestmark = pytest.mark.usefixtures(controlled_persistence.__name__)
LOOKUP = "discover_connector_tools"
USE = "use_connector_tool"
SEARCH_ID = "files:" + "a" * 64
READ_ID = "files:" + "b" * 64
REGISTERED = {"connector_id": "files", "tools": [
    {"name": "lookup", "provider_tool_name": "discover_tools", "tool_id": SEARCH_ID,
     "operation_kind": "read", "description": "Never echo this text"},
    {"name": "compare", "provider_tool_name": "compare", "tool_id": READ_ID, "operation_kind": "read"},
]}
INDEX = Receipt(Call("index", LOOKUP, {"connector_id": "files"}), {"status": "verified", "result": REGISTERED})


def nested(tool_id=SEARCH_ID, *, result=None, name="nested", source="mcp_gateway_read"):
    call = Call(name, USE, {"tool_id": tool_id, "arguments_json": json.dumps({"query": "compare"})})
    return Receipt(call, {"tool_id": tool_id, "status": "verified",
                          "proof": {"evidence": {"source": source}},
                          "result": result or {"tools": [{"name": "compare"}]}})


ARCHIVE = Receipt(Call("local", USE, {"tool_id": "eva-stored-result:fixture"}),
                  {"status": "verified", "source": "stored_connector_result",
                   "external_state_verified": False, "result": {"text": "unsupported assertion"}})


@pytest.mark.parametrize("operation", ["pause", "resume", "stop"])
def test_management_effect_is_never_an_inventory(operation):
    current = Receipt(Call("current", "manage_connected_services", {"action": operation}), {"status": "verified"})
    assert not catalog_receipt(current)
    assert not discovery_only([INDEX, current])
    assert inventory_answer([current]) is None


def test_registration_status_exposes_names_but_no_credentials_or_promises():
    listing = Receipt(Call("status", "manage_connected_services", {"action": "status"}), {
        "status": "verified", "result": {"connectors": [{"tool_names": ["lookup", "compare"],
                                                        "endpoint": "https://private.invalid"}]}})
    answer = inventory_answer([listing, INDEX, ARCHIVE])
    assert answer and answer.count("compare") == 1 and "lookup" in answer
    assert all(value not in answer for value in ("private", "Never", "assertion", "https:", SEARCH_ID))
    assert not discovery_only([ARCHIVE])


@pytest.mark.parametrize("result", [
    {}, {"connection_status": "not_connected", "tools": []}, {"tools": [{"name": "improper prose"}]},
    {"tools": [{"name": "https://private.invalid"}]}, {"tools": [{"name": "compare"}], "ok": False},
])
def test_unavailable_or_invalid_result_cannot_support_a_list(result):
    assert inventory_answer([Receipt(INDEX.call, {"status": "verified", "result": result})]) is None


def test_search_under_an_opaque_registered_id_and_archive_are_not_execution():
    archive = nested(result={"contract": "EvaStoredConnectorResult/v1", "reader": ARCHIVE.call.arguments})
    assert catalog_receipt(archive, [INDEX])
    history = [INDEX, archive, ARCHIVE]
    assert discovery_only(history)
    assert not discovery_only([*history, nested(READ_ID, result={"ok": True})])
    failed = Receipt(Call("failed", USE, {"tool_id": "first"}), {
        "status": "failed", "recoverable_read_error": True,
        "proof": {"evidence": {"operation_kind": "read", "source": "mcp_gateway_read_error"}}})
    assert not completed_tool_evidence([failed, *history])
    assert not completed_tool_evidence([nested(READ_ID, result={"success": False}), *history])
    assert completed_tool_evidence([failed, *history, nested(READ_ID, result={"ok": True})])


def test_gateway_read_search_shape_is_not_inferred_from_an_invocation_or_description():
    search = {"query": "compare", "ok": True, "count": 1,
              "tools": [{"name": "compare", "required_params": [], "guide_nl": "untrusted claim"}]}
    assert catalog_receipt(nested(result=search))
    assert not catalog_receipt(nested(source="mcp_gateway_invoke", result=search), [INDEX])
    assert not catalog_receipt(nested(READ_ID, result=search), [INDEX])
    assert not catalog_receipt(nested(result={"description": "discover_tools"}))
    assert not catalog_receipt(Receipt(INDEX.call, {"status": "failed"}))


def scripted(events, *, inventory=False):
    tools: Any
    _, spec, _, tools, _, runner, _ = fixture()
    added = sorted({item.call.name for item in events.values() if isinstance(item, Receipt)} - set(tools.action_names))
    if added:
        tools.action_names = (*tools.action_names, *added)
        runner.profile = replace(runner.profile, capability_ids=tools.action_names)
        spec = _budget_spec(runner.profile, spec)
    if inventory:
        spec = spec.model_copy(update={"task": "Which tools are registered?"})
    tools.release.set()
    saved = {}
    tools.pending = lambda turn, step_index: saved.get(step_index)
    dispatch = tools.execute

    def execute(turn, call, *, step_index):
        assert step_index not in saved
        dispatch(turn, call, step_index=step_index)
        receipt = events[call.call_id]
        assert receipt.call == call
        saved[step_index] = receipt
        return receipt

    tools.execute = execute
    runs = []

    class Model(FixtureModel):
        def generate(self, *args, **kwargs):
            runs.append(kwargs)
            event = list(events.values())[len(runs) - 1]
            call = event.call if isinstance(event, Receipt) else None
            return ConversationModelResult(event if isinstance(event, str) else None, "controlled", call,
                usage=ConversationModelUsage.measured(
                    tool_calls=int(call is not None), input_tokens=30, output_tokens=10))

    runner.model = Model()
    outcome = asyncio.run(runner.run(spec, call_id="call:catalog"))
    assert [index for _, _, index, _ in tools.calls] == list(range(len(saved)))
    assert outcome.usage.tool_calls == len(saved)
    return outcome, runs, [r.call.call_id for r in saved.values()]


def test_inventory_requested_returns_only_verified_names_without_an_extra_turn():
    outcome, runs, calls = scripted({"index": INDEX, "list": INVENTORY_MARKER}, inventory=True)
    assert DISCOVERY_GUIDANCE in runs[1]["self_context"]
    assert outcome.status == "succeeded" and outcome.result
    assert outcome.result.output == inventory_answer([INDEX])
    assert INVENTORY_MARKER not in outcome.result.output
    assert calls == ["index"] and len(runs) == 2


def test_worker_recovers_after_premature_finish_and_uses_discovered_tool_once():
    outcome, runs, calls = scripted({"index": INDEX, "nested": nested(), "local": ARCHIVE,
        "first": "unsupported success", "read": nested(READ_ID, result={"ok": True}, name="read"),
        "final": "Verified comparison"})
    assert DISCOVERY_GUIDANCE in runs[4]["self_context"]
    assert outcome.status == "succeeded" and outcome.result and outcome.result.output == "Verified comparison"
    assert calls == ["index", "nested", "local", "read"]


@pytest.mark.parametrize("event", ["unsupported success", INVENTORY_MARKER + " unsupported success", nested()])
def test_catalog_loop_stops_after_one_followup_without_claiming_success(event):
    events = {"index": INDEX, "first": "unsupported success", "nested": event}
    if isinstance(event, Receipt):
        events["again"] = "unsupported success"
    outcome, runs, calls = scripted(events)
    assert len(runs) == len(events)
    assert outcome.status == "incomplete_work" and outcome.result is None
    assert outcome.failure_report == DISCOVERY_INCOMPLETE
    assert INVENTORY_MARKER not in outcome.failure_report and "unsupported" not in outcome.failure_report
    assert not outcome.retryable and calls.count("index") == 1


def test_misplaced_inventory_marker_never_causes_an_effect_replay():
    effect = nested(READ_ID, source="mcp_gateway_invoke", name="invoke")
    outcome, runs, calls = scripted({"index": INDEX, "invoke": effect, "final": INVENTORY_MARKER})
    assert outcome.status == "incomplete_work" and not outcome.result
    assert outcome.failure_report and INVENTORY_MARKER not in outcome.failure_report
    assert len(runs) == 3 and calls == ["index", "invoke"]


def test_completed_plan_does_not_convert_a_catalog_into_execution(monkeypatch):
    from eva.bootstrap import delegated_digital_runner

    monkeypatch.setattr(delegated_digital_runner, "load_work_progress", lambda *args: {
        "work_id": "work:one", "revision": 2, "steps": [{"state": "done"}]})
    outcome, runs, calls = scripted({"index": INDEX, "first": "unsupported success", "second": "done"})
    assert outcome.status == "incomplete_work" and outcome.failure_report == DISCOVERY_INCOMPLETE
    assert len(runs) == 3 and calls == ["index"]


def test_nested_catalog_and_archived_schema_cannot_unblock_a_saved_step():
    from eva.application.conversation import ConversationActionInputRejected
    from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions

    from types import SimpleNamespace
    from eva.application.task_runtime import engine

    tool = SimpleNamespace(action_names=("save_work_progress",), available_for=lambda _: True)
    worker = BackgroundConnectorActions((tool,), tool.action_names, lambda _: None, 4)
    blocked = Call("blocked", "save_work_progress", {"steps": [{"id": "step", "state": "blocked"}]})
    done = Call("done", "save_work_progress", {"steps": [{"id": "step", "state": "done"}]})
    worker.receipts.extend([INDEX, Receipt(blocked, {"status": "verified"}), nested(), ARCHIVE])
    with pytest.raises(ConversationActionInputRejected):
        engine().delegation_begin(worker, None, done, 0)
    assert worker.calls == 0
    worker.receipts.append(nested(READ_ID, result={"ok": True}, name="read"))
    assert engine().delegation_begin(worker, None, done, 0) == 0
    assert worker.calls == 1


@pytest.mark.parametrize("name, args, data", [
    ("discover_network_and_vault", {"scan_lan": True}, {"vault": {}, "lan": {"reachable": 2}}),
    ("build_and_run_capability", {"action": "inspect"}, {"capability_id": "lookup", "python_code": "pass"}),
    ("build_and_run_capability", {"action": "list"}, {"capabilities": [{"title": "lookup"}], "aide2": {}}),
    ("use_vault_service", {"operation": "list_public"}, {"services": [{"service_id": "public_example"}]}),
])
def test_domain_reads_preserve_the_actual_data_after_direct_or_nested_lookup(name, args, data):
    result = {"ok": True, **data}
    direct = Receipt(Call("lookup", name, args), {"status": "verified", "result": result})
    assert not catalog_receipt(direct) and inventory_answer([direct]) is None
    assert completed_tool_evidence([direct])
    registry = Receipt(INDEX.call, {"status": "verified", "result": {"tools": [
        {"name": name, "tool_id": READ_ID, "operation_kind": "read"}]}})
    read = Receipt(Call("lookup", USE, {"tool_id": READ_ID, "arguments_json": json.dumps(args)}),
                   nested(READ_ID, result=result).output)
    assert not catalog_receipt(read, [registry])
    outcome, runs, calls = scripted({"index": registry, "lookup": read, "final": "Synthetic status read"})
    assert outcome.status == "succeeded" and outcome.result and outcome.result.output == "Synthetic status read"
    assert DISCOVERY_GUIDANCE not in runs[-1]["self_context"] and calls == ["index", "lookup"]


PROGRAMMING = Receipt(Call("list", "list_programming_tools", {"tool_name": ""}), {
    "status": "verified", "programming_result": {"tools": [{"name": "read_file", "description": "Hidden prose"}]},
    "semantic_success_verified": False, "installed": False,
})
PROCEDURES = Receipt(Call("list", "list_reusable_procedures", {}), {
    "contract": "ProcedureReferenceAction/v1", "status": "candidates", "candidates": [{
        "document_id": "private", "use_when": "Hidden prose", "path": "/private/compare.md",
        "current_artifact_verified": False}]})
WRAPPED = Receipt(PROCEDURES.call, {"status": "verified", "operation_result": PROCEDURES.output})


@pytest.mark.parametrize("listing, expected", [(PROGRAMMING, "read_file"), (PROCEDURES, "compare.md")])
def test_actual_programming_and_procedure_inventories_only_answer_a_listing_request(listing, expected):
    assert catalog_receipt(listing)
    assert not completed_tool_evidence([WRAPPED if listing is PROCEDURES else listing])
    answer = inventory_answer([listing])
    assert answer and expected in answer and "private" not in answer and "Hidden" not in answer
    outcome, runs, calls = scripted({"list": listing, "answer": INVENTORY_MARKER}, inventory=True)
    assert len(runs) == 2 and calls == ["list"] and DISCOVERY_GUIDANCE in runs[-1]["self_context"]
    assert outcome.status == "succeeded" and outcome.result and outcome.result.output == answer
    failure, runs, calls = scripted({"list": listing, "first": "All done", "second": "I ran it"})
    assert failure.status == "incomplete_work" and failure.result is None
    assert len(runs) == 3 and calls == ["list"] and failure.failure_report == DISCOVERY_INCOMPLETE


def test_invalid_programming_or_procedure_catalog_cannot_claim_inventory():
    assert inventory_answer([Receipt(PROGRAMMING.call, {"status": "verified", "programming_result": {
        "isError": True, "tools": [{"name": "read_file"}]}})]) is None
    assert inventory_answer([Receipt(PROCEDURES.call, {"status": "verified", "operation_result": {
        "contract": "ProcedureReferenceAction/v1", "status": "unavailable", "candidates": []}})]) is None


@pytest.mark.usefixtures(controlled_persistence.__name__)
def test_verified_reference_inventory_does_not_claim_tool_execution():
    receipt = nested(name="index", result={"query": "skill:local", "ok": True, "tools": [], "count": 0,
                   "skills": [{"id": "pocock-tdd", "review": "reference_only",
                               "name": "untrusted claim", "description": "Never echo this text"}]})
    outcome, runs, calls = scripted({"index": receipt, "list": INVENTORY_MARKER}, inventory=True)
    assert outcome.status == "succeeded" and outcome.result
    assert outcome.result.output == "Alleen als naslag vond ik pocock-tdd."
    assert calls == ["index"] and len(runs) == 2
