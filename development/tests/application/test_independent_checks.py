"""A blocked task can finish multiple independent checks without a new grant."""
import asyncio
import copy
import hashlib
import json
from typing import Any, cast

import pytest

from eva.adapters.connectors.independent_checks import IndependentChecks, useful_read
from eva.application.connector_receipts import stored_result_manifest, encode_connector_result
from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionReceipt as Receipt,
    ConversationModelResult, ConversationModelUsage,
)
import eva.bootstrap.delegated_digital_runner as runner_module
from tests.application.test_delegated_digital_runner import Tools, fixture, controlled_persistence

USE = "use_connector_tool"
SAVE = "save_work_progress"
PROGRAM = "use_programming_tool"


def source():
    data = {"first": "a", "second": "b"}
    raw = encode_connector_result(data)
    manifest = stored_result_manifest("a"*64, data, raw, hashlib.sha256(raw).hexdigest())
    return Receipt(Call("old", USE, {"tool_id": "original", "arguments_json": "{}"}),
                   {"status": "verified", "result": manifest})


def select(token, field="first", suffix=""):
    return Call("select" + field + suffix, USE, {"tool_id": token, "arguments_json": json.dumps(
        {"pointer": "/" + field, "offset": 0, "limit": 1024, "query": None}) + suffix})


def page(call, text="ok"):
    return Receipt(call, {"status": "verified", "source": "stored_connector_result",
        "external_state_verified": False, "result": {"contract": "EvaStoredConnectorPage/v1",
        "external_state_verified": False, "found": True, "text": text, "offset": 0,
        "pointer": json.loads(call.arguments["arguments_json"])["pointer"],
        "sha256": call.arguments["tool_id"].rsplit(":", 1)[1]}})


@pytest.mark.parametrize("mode", ["both", "outside", "empty", "wrong_hash", "repeat", "no_readback", "blocked_then_done", "rejection", "disappeared"])
def test_finish_remaining_checks_with_one_real_blocker(monkeypatch, mode):
    monkeypatch.setattr(Tools, "action_names", (*Tools.action_names, SAVE))
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    blocked = {"id": "delivery", "state": "blocked", "title": "Handover", "evidence": "Physical visit"}
    plan = {"work_id": spec.work_id, "revision": 1, "steps": [blocked,
        *({"id": key, "state": "pending", "title": key, "evidence": ""} for key in ["first", "second"])]}
    monkeypatch.setattr(runner_module, "load_work_progress", lambda *args: None if mode == "disappeared" and plan["revision"] > 1 else copy.deepcopy(plan))
    saved = {0: source()}
    token = cast(dict[str, Any], saved[0].output["result"])["reader"]["tool_id"]
    monkeypatch.setattr(tools, "pending", lambda turn, *, step_index: saved.get(step_index))
    dispatch = tools.execute

    def execute(turn, call, *, step_index):
        receipt = dispatch(turn, call, step_index=step_index)
        if call.name == SAVE:
            if mode != "no_readback":
                plan.update(revision=plan["revision"]+1, steps=call.arguments["steps"])
        else:
            assert call.name == USE and call.arguments["tool_id"] == token
            receipt = page(call, "" if mode == "empty" or mode == "blocked_then_done" and step_index == 1 else "evidence")
            if mode == "wrong_hash":
                cast(dict[str, Any], receipt.output["result"])["sha256"] = "0"*64
        saved[step_index] = receipt
        return receipt

    tools.execute = execute

    class Model:
        def generate(self, *args, **kwargs):
            names = kwargs["available_actions"]
            action = None
            if any("Eén laatste controle" in item for item in kwargs["self_context"]):
                index = plan["revision"]
                key = plan["steps"][index]["id"] if index < 3 else ""
                if names == (USE,):
                    action = select("external-write" if mode == "outside" else token, key)
                    if mode == "repeat" and index == 2:
                        action = select(token, "first", " ")
                elif names == (SAVE,):
                    steps = copy.deepcopy(plan["steps"])
                    if mode == "blocked_then_done" and index == 1:
                        steps[index].update(state="blocked", evidence="No matching rows")
                    else:
                        steps[index].update(state="done", evidence="Compared " + key)
                    action = Call("save"+key, SAVE, {"steps": steps, "handoff": "Physical visit"})
                else:
                    assert not names
            message = (runner_module._INTERNAL_TOOL_REJECTION_MARKER if mode == "rejection"
                       and plan["revision"] > 1 else "Handover still pending.")
            return ConversationModelResult(None if action else message,
                "fixture", action, usage=ConversationModelUsage.measured(
                    tool_calls=int(action is not None), input_tokens=30, output_tokens=10))

    monkeypatch.setattr(runner, "model", Model())
    result = asyncio.run(runner.run(spec, call_id="call:independent"))
    assert result.status == "incomplete_work" and result.result is None
    assert plan["steps"][0] == blocked
    assert [r[1] for r in tools.calls] == {"both": [USE, SAVE]*2, "outside": [], "repeat": [USE, SAVE],
        "blocked_then_done": [USE, SAVE]*2, "rejection": [USE, SAVE], "disappeared": [USE, SAVE],
        "empty": [USE], "wrong_hash": [USE], "no_readback": [USE, SAVE]}[mode]
    assert plan["revision"] == {"both": 3, "repeat": 2, "blocked_then_done": 3, "rejection": 2, "disappeared": 2}.get(mode, 1)


def test_task_file_can_only_be_read_from_exact_earlier_write():
    path = "/workspace/notes.txt"
    write = Receipt(Call("write", "write_programming_file", {"path": path, "mode": "rewrite", "content": "ok"}),
                    {"status": "verified", "programming_result": {"isError": False}})
    choices = IndependentChecks([write], {PROGRAM, USE})
    assert choices.names == {PROGRAM}
    def call(name, args):
        return Call("check", PROGRAM, {"tool_name": name, "arguments_json": args})
    args = json.dumps({"path": path})
    read = call("read_file", args)
    assert choices.permits(read)
    for wrong in [call("write_file", args), call("read_file", '{"path":"/workspace/other"}'),
                  call("read_file", '{"path":"other","path":"/workspace/notes.txt"}'),
                  call("read_file", '{"path":"/workspace/notes.txt","other":true}')]:
        assert not choices.permits(wrong)
    result = Receipt(read, {"status": "verified", "programming_result": {"isError": False, "text": "ok"}})
    assert useful_read(result)
    assert not IndependentChecks([write, result], {PROGRAM}).names
    assert IndependentChecks([result, write], {PROGRAM}).permits(read)
    result.output["programming_result"] = {"isError": False, "content": [{"type":"text", "text":"ok"}]}
    assert useful_read(result)
    result.output["programming_result"]["isError"] = True
    assert not useful_read(result)


def test_previous_selection_cannot_be_repeated_as_batch():
    r = source()
    token = cast(dict[str, Any], r.output["result"])["reader"]["tool_id"]
    first = select(token)
    choices = IndependentChecks([r, page(first)], {USE})
    call = Call("batch", USE, {"tool_id": token, "arguments_json": json.dumps(
        {"selections": [json.loads(str(first.arguments["arguments_json"]))]})})
    assert not choices.permits(call)


def test_document_retained_body_may_read_content_only():
    from eva.application.connector_receipts import retained_action_body
    from eva.contracts.canonical_json import canonical_sha256
    document = Receipt(Call("saved", "save_workspace_document",
        {"path": "notes.txt", "content": "a" * 10000}), {"status": "verified"})
    body = retained_action_body(document)
    raw = encode_connector_result(body)
    manifest = stored_result_manifest("b"*64, body, raw, hashlib.sha256(raw).hexdigest())
    manifest.update(preview="", preview_omitted=True)
    view: dict[str, Any] = {"ancestor_model_projection": {"contract": "EvaRetainedActionBodyModelView/v1", "manifest": manifest,
        "source": {"thread_id": "doc", "call_id": "saved", "step_index": 0, "observation_key": "action_body",
                   "receipt_sha256": canonical_sha256(document.output), "proof_sha256": canonical_sha256(None),
                   "source_ingress_sha256": "c"*64}}}
    choices = IndependentChecks([Receipt(document.call, document.output, model_output=view)], {USE})
    token = manifest["reader"]["tool_id"]
    assert choices.permits(select(token, "call/arguments/content"))
    assert not choices.permits(select(token, "call/call_id"))
    assert not choices.permits(select(token, "output/status"))


@pytest.mark.parametrize("change", ["matching", "pointer", "offset", "empty", "wrong_hash", "truncated_batch"])
def test_one_exact_stored_selection_can_advance_only_local_analysis(change):
    from eva.adapters.connectors.delegated_completion import completed_tool_evidence
    initial = source()
    choices = IndependentChecks([initial], {USE})
    token, = choices.readers
    calls = [select(token, field) for field in ("first", "second")]
    pages = [page(item).output["result"] for item in calls]
    selections = [json.loads(str(c.arguments["arguments_json"])) for c in calls]
    call = Call("batch", USE, {"tool_id": token, "arguments_json": json.dumps({"selections": selections})})
    assert choices.permits(call)
    if change == "truncated_batch":
        pages.pop()
    elif change != "matching":
        cast(dict[str, Any], pages[-1]).update({
            "pointer": {"pointer": "/other"}, "offset": {"offset": 2},
            "empty": {"text": " "}, "wrong_hash": {"sha256": "f"*64},
        }[change])
    receipt = Receipt(call, {"source": "stored_connector_result", "status": "verified",
        "external_state_verified": False, "result": {"contract": "EvaStoredConnectorPages/v1",
        "sha256": token.rsplit(":", 1)[1], "external_state_verified": False, "pages": pages}})
    assert not completed_tool_evidence([receipt])
    assert choices.after_check(receipt, completed_tool_evidence) == {SAVE}
    assert choices.blocked_only == (change != "matching")
    assert IndependentChecks([initial, receipt], {USE}).after_check(receipt, completed_tool_evidence) == set()
