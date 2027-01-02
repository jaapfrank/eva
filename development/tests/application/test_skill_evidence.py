"""Synthetic local MCP receipts, including replay in the worker's real conversation loop."""
from __future__ import annotations

import asyncio
import hashlib
import json

import pytest
from tests.application.test_delegated_digital_runner import (
    Model as FixtureModel,
)
from tests.application.test_delegated_digital_runner import (
    controlled_persistence,
    fixture,
)
from tests.application.test_tool_discovery import ARCHIVE, INDEX, scripted

from eva.adapters.connectors.delegated_completion import completed_tool_evidence
from eva.adapters.connectors.mcp_gateway import McpGatewayConfig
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
from eva.application.skill_evidence import SkillGap, skill_followup_allowed, skill_gap
from eva.application.skill_guidance import recovery_guidance
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog
from eva.providers.mcp_discovery import McpExecutionBinding, _check_delegated_fields
from eva.providers.mcp_gateway import parse_mcp_gateway_catalog

pytestmark = pytest.mark.usefixtures(controlled_persistence.__name__)
BUILD, REPAIR = "build_and_run_capability", "aide2_zelfontwikkeling_en_herstel"
SPECS = {s.descriptor.name: s for s in parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))}
OWNER = "configured-catalog-" + "0" * 32
CID = "double_test"
CODE = "def run_capability(ctx, params):\n    return {'answer': 2 * params['a']}"
CHECKS = [{"a": a, "_expect": {"answer": a * 2}} for a in (2, 4)]
DIGEST = hashlib.sha256(CODE.encode()).hexdigest()
SUITE = hashlib.sha256(json.dumps(CHECKS, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
ANSWER = {"ok": True, "capability_id": CID, "output": {"answer": 14}, "code_sha256": DIGEST}
PROVEN = {"passed_cases": 2, "total_cases": 2, "suite_sha256": SUITE}
BUILT = {**ANSWER, **PROVEN, "status": "created_and_verified", "verified": True, "test_output": ANSWER["output"]}
EVALUATED = {**PROVEN, "ok": True, "installed": True, "promoted": True, "code_sha": DIGEST, "capability_id": CID}
FAILED = {"ok": False, "status": "execution_failed", "capability_id": CID, "retry_safe": True}


def request(action="run", *, params=None, cid=CID):
    return {"action": action, "capability_id": cid, "service_id": "", "description": "", "title": "",
            "python_code": CODE if action == "create_or_update" else "",
            "params_json": json.dumps(params if params is not None else {"a": 7})}


def evolve(*, apply=True):
    return {"actie": "evolueer_vaardigheid", "doel_pad_of_id": CID, "pas_direct_toe": apply,
            "hypothese_of_doel": "double", "nieuwe_code_of_json": CODE, "test_cases_of_pytest": json.dumps(CHECKS)}


def invocation(identifier, args, result, *, nested=True, connector=OWNER):
    name = REPAIR if "actie" in args else BUILD
    output = {"status": "verified", "operation_kind": "invoke", "result": result}
    if not nested:
        return Receipt(Call(identifier, name, args), output)
    spec = SPECS[name]
    token = connector + ":" + spec.configuration_sha256
    call = Call(identifier, "use_connector_tool", {"tool_id": token, "arguments_json": json.dumps(args)})
    return Receipt(call, {**output, "connector_id": connector, "tool_id": token, "external_state_verified": False,
        "catalog_sha256": spec.execute_catalog_sha256, "tool_configuration_sha256": spec.configuration_sha256,
        "proof": {"evidence": {"source": "mcp_gateway_invocation_response", "external_state_verified": False,
                               "tool_configuration_sha256": spec.configuration_sha256,
                               "observation": result, "observation_sha256": canonical_sha256(result)}}})


def create(**kwargs):
    return request("create_or_update", params={"a": 7, "_checks": CHECKS, **kwargs})


@pytest.mark.parametrize("nested", [False, True])
def test_failure_needs_a_proven_repair_and_the_actual_input(nested):
    bad = invocation("first", request(), FAILED, nested=nested)
    history = [bad, INDEX, invocation("inspect", request("inspect"), {"ok": True}, nested=nested), ARCHIVE]
    assert skill_gap(history) == SkillGap("repair_required", True)
    assert not completed_tool_evidence(history)
    assert not skill_followup_allowed(history, invocation("repeat", request(), ANSWER, nested=nested).call)
    history.append(invocation("promote", evolve(), EVALUATED, nested=nested))
    assert skill_gap(history) == SkillGap("run_required", True)
    assert not completed_tool_evidence(history)
    for wrong in (
        invocation("check", request(params={"a": 2}), ANSWER, nested=nested),
        invocation("other", request(cid="other"), {**ANSWER, "capability_id": "other"}, nested=nested),
        invocation("version", request(), {**ANSWER, "code_sha256": "f" * 64}, nested=nested),
    ):
        assert not completed_tool_evidence([*history, wrong])
    actual = invocation("check", request(), ANSWER, nested=nested)
    assert skill_followup_allowed(history, actual.call, recovering=True)
    assert completed_tool_evidence([*history, actual])


@pytest.mark.parametrize("patch", [
    {"verified": False}, {"total_cases": 3}, {"code_sha256": "f" * 64}, {"suite_sha256": "absent"},
    {"capability_id": "something_else"}, {"output": {}}, {"test_output": {"answer": 0}},
    {"output": {"status": "failed"}, "test_output": {"status": "failed"}},
])
def test_malformed_success_cannot_verify_execution(patch):
    forged = invocation("create", create(), {**BUILT, **patch})
    assert not completed_tool_evidence([forged])
    assert not completed_tool_evidence([forged, invocation("valid", request(), ANSWER)])


def test_current_inputs_and_tests_are_distinct_and_zero_argument_runs_still_work():
    assert completed_tool_evidence([invocation("zero", request(params={}), ANSWER)])
    assert completed_tool_evidence([invocation("created", create(), BUILT)])
    assert not completed_tool_evidence([invocation("none", request("create_or_update"), BUILT)])
    assert not completed_tool_evidence([invocation("duplicate", create(_checks=CHECKS[:1] * 2), BUILT)])
    no_input = invocation("tested", request("create_or_update", params={"_checks": CHECKS}), BUILT)
    assert skill_gap([no_input]) == SkillGap("run_required", True)
    assert completed_tool_evidence([no_input, invocation("actual", request(), ANSWER)])


def test_diagnostics_and_dry_runs_are_not_permissions_to_modify_a_skill():
    dry = invocation("dry", evolve(apply=False), {**EVALUATED, "installed": False, "promoted": False})
    assert skill_gap([dry]) is None
    outcome, runs, calls = scripted({"dry": dry, "final": "Synthetic comparison"})
    assert calls == ["dry"] and len(runs) == 2 and outcome.status == "succeeded"
    broken = invocation("broken", request(), FAILED)
    assert not completed_tool_evidence([broken, dry])
    no_promotion = invocation("test", evolve(), {**EVALUATED, "installed": False, "promoted": False})
    assert not completed_tool_evidence([broken, no_promotion])


@pytest.mark.parametrize("field", ["tool_id", "catalog_sha256", "tool_configuration_sha256", "connector_id", "proof"])
def test_only_the_actual_host_bound_skill_receipt_can_supply_evidence(field):
    item = invocation("bad", create(), BUILT)
    mismatched = Receipt(item.call, {**item.output, field: None})
    assert skill_gap([mismatched]) == SkillGap("evidence_missing", False)
    assert not completed_tool_evidence([mismatched])


def test_failure_on_one_connector_cannot_be_cleared_by_another():
    bad = invocation("bad", request(), FAILED)
    other = invocation("other", create(), BUILT, connector="configured-catalog-" + "1" * 32)
    assert not completed_tool_evidence([bad, other])
    assert not skill_followup_allowed([bad], other.call, recovering=True)


@pytest.mark.parametrize("status,reason", [
    ("checks_required", "checks_required"), ("verification_failed", "repair_required"),
    ("execution_failed", "repair_required"), ("pending_checks", "repair_required"),
])
def test_bounded_recovery_uses_the_same_task_and_does_not_repeat_a_failed_call(status, reason):
    original = request() if status in ("execution_failed", "pending_checks") else create()
    if status == "checks_required":
        original = request("create_or_update")
    if status == "verification_failed":
        original["python_code"] = CODE.replace("2 *", "3 *")
    bad = invocation("broken", original, {**FAILED, "status": status})
    fixed = invocation("fixed", create(), BUILT)
    assert skill_gap([bad]) == SkillGap(reason, True)
    assert not skill_followup_allowed([bad], bad.call, recovering=True)
    assert not skill_followup_allowed([bad], invocation("other", create(a=2), BUILT).call, recovering=True)
    assert not skill_followup_allowed([bad], Call("unrelated", "send", {}), recovering=True)
    result, runs, calls = scripted({"broken": bad, "premature": "unsupported success", "fixed": fixed,
                                    "answer": "The controlled result is 14."})
    assert result.status == "succeeded" and result.result and result.result.output == "The controlled result is 14."
    assert calls == ["broken", "fixed"] and recovery_guidance(reason) in runs[2]["self_context"]


@pytest.mark.parametrize("safe", [False, True])
def test_unresolved_failure_cannot_be_reported_as_success_or_trigger_an_effect(safe):
    bad = invocation("broken", request(), {**FAILED, "retry_safe": safe})
    result, runs, calls = scripted({"broken": bad, "premature": "unsupported success", "repeat": invocation("repeat", request(), FAILED)})
    assert len(runs) == (3 if safe else 2) and calls == ["broken"]
    assert result.status == "incomplete_work" and result.result is None
    assert result.failure_report and "unsupported" not in result.failure_report


def test_each_new_undispatched_slot_can_repair_fields_once_in_the_same_attempt():
    _, spec, _, tools, _, runner, _ = fixture()
    tools.release.set()
    dispatch = tools.execute
    events = [
        invocation("find", {"action": "list", "params_json": "{}"}, {"ok": True}),
        invocation("listed", request("list", params={}), {"ok": True}),
        invocation("trial", {k: v for k, v in evolve(apply=False).items() if k != "hypothese_of_doel"}, EVALUATED),
        invocation("tried", evolve(apply=False), {**EVALUATED, "installed": False, "promoted": False}),
    ]
    slots = []
    replies = iter(events)

    def execute(turn, call, *, step_index):
        slots.append(step_index)
        item = next(row for row in events if row.call == call)
        token = call.arguments["tool_id"]
        args = json.loads(call.arguments["arguments_json"])
        schema = SPECS[REPAIR if "actie" in args else BUILD]
        _check_delegated_fields(McpExecutionBinding(schema, McpGatewayConfig("https://example.invalid", "synthetic"), OWNER, token), args)
        dispatch(turn, call, step_index=step_index)
        return item

    class Model(FixtureModel):
        def generate(self, *args, **kwargs):
            item = next(replies, None)
            return ConversationModelResult(None if item else "Compared locally", "controlled", item.call if item else None,
                usage=ConversationModelUsage.measured(tool_calls=int(item is not None), input_tokens=30, output_tokens=10))

    tools.execute = execute
    runner.model = Model()
    outcome = asyncio.run(runner.run(spec, call_id="call:two-repairs"))
    assert outcome.status == "succeeded" and slots == [0, 0, 1, 1]
    assert outcome.usage.tool_calls == 2


@pytest.mark.parametrize("event", [
    {"status": "executor_unavailable"}, {"interrupted": True}, {"retry_safe": False}, {"proof": {}},
])
def test_uncertain_execution_never_moves_to_another_id_or_delegation(event):
    bad = invocation("first", create(), {**FAILED, **event})
    if "proof" in event:
        bad = Receipt(bad.call, {**bad.output, "proof": {}})
    gap = skill_gap([bad])
    assert gap and not gap.retry_safe
    for new in (Call("second", "start_digital_work", {"task": "run the same action"}),
                invocation("same", {**create(), "capability_id": "renamed"}, BUILT).call,
                invocation("new", evolve(), EVALUATED).call):
        assert not skill_followup_allowed([bad], new)
        assert not skill_followup_allowed([bad], new, recovering=True)


def test_direct_durable_gateway_needs_the_local_schema_binding_and_unchanged_observation():
    output = invocation("build", create(), BUILT).output.copy()
    output.update(durable=True, transport="mcp_gateway")
    output.pop("tool_id")
    output.pop("connector_id")
    proof = output["proof"]
    assert isinstance(proof, dict) and isinstance(proof["evidence"], dict)
    proof["evidence"]["invocation_request_sha256"] = "b" * 64
    direct = invocation("build", create(), BUILT, nested=False).call
    assert completed_tool_evidence([Receipt(direct, output)])
    for field in ("proof", "tool_configuration_sha256", "catalog_sha256", "transport"):
        assert not completed_tool_evidence([Receipt(direct, {**output, field: None})])
    altered = {**BUILT, "output": {"answer": 999}, "test_output": {"answer": 999}}
    assert not completed_tool_evidence([Receipt(direct, {**output, "result": altered})])
    assert not completed_tool_evidence([Receipt(direct, {**output, "result": altered, "proof": None})])


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("status", ["verification_failed", "execution_failed"])
@pytest.mark.parametrize("via_repair", [False, True])
@pytest.mark.parametrize("replacement", [
    [{"a": 0, "_expect": {"answer": 0}}, {"a": 1, "_expect": {"answer": 2}}],
    [CHECKS[0], {"a": 4, "_expect": {"answer": 9}}],
    [CHECKS[0], {"a": 5, "_expect": CHECKS[1]["_expect"]}],
])
def test_failed_build_cannot_discard_or_weaken_exact_checks_on_replay(status, replacement, via_repair, nested):
    failed = invocation("first", {**create(), "python_code": CODE.replace("2 *", "3 *")},
                        {**FAILED, "status": status}, nested=nested)
    if via_repair:
        args = {**evolve(), "test_cases_of_pytest": json.dumps(replacement)}
    else:
        args = create(_checks=replacement)
    success = invocation("new", args, EVALUATED if via_repair else BUILT, nested=nested)
    replayed = [failed, INDEX, ARCHIVE, failed]
    assert not skill_followup_allowed(replayed, success.call)
    assert not skill_followup_allowed(replayed, success.call, recovering=True)
    # Even if the weaker suite was already recorded by an older worker, it cannot certify this job.
    history = [*replayed, success, invocation("ran", request(), ANSWER, nested=nested)]
    assert not completed_tool_evidence(history)
    assert skill_gap(history) == SkillGap("evidence_missing", False)


@pytest.mark.parametrize("via_repair", [False, True])
def test_repair_can_preserve_reorder_and_extend_original_suite(via_repair):
    failed = invocation("first", {**create(), "python_code": CODE.replace("2 *", "3 *")},
                        {**FAILED, "status": "verification_failed"})
    expanded = [CHECKS[1], {"a": 6, "_expect": {"answer": 12}}, CHECKS[0]]
    args = {**evolve(), "test_cases_of_pytest": json.dumps(expanded)} if via_repair else create(_checks=expanded)
    candidate = invocation("extend", args, {**(EVALUATED if via_repair else BUILT),
        "passed_cases": 3, "total_cases": 3, "suite_sha256": hashlib.sha256(
            json.dumps(expanded, sort_keys=True, separators=(",", ":")).encode()).hexdigest()})
    assert skill_followup_allowed([failed], candidate.call, recovering=True)
    receipts = [failed, candidate]
    if via_repair:
        receipts.append(invocation("actual", request(), ANSWER))
    assert completed_tool_evidence(receipts)


@pytest.mark.parametrize("bad_input,bad_output,reason", [
    (True, False, "fixture_input"), (False, True, "fixture_output"), (True, True, "fixture_both"),
])
def test_bad_fixtures_get_specific_guidance_without_copying_values(bad_input, bad_output, reason):
    checks = [{**c, **({"source_id": "untrusted"} if bad_input else {}),
               **({"_expect": {"rows": ["untrusted"]}} if bad_output else {})} for c in CHECKS]
    rejected = invocation("first", create(_checks=checks), {**FAILED, "status": "checks_required"})
    assert skill_gap([rejected]) == SkillGap(reason, True)
    hint = recovery_guidance(reason)
    assert "untrusted" not in hint and "source_id" not in hint and "afgekeurd" in hint
    fixed = invocation("fixed", create(), BUILT)
    assert skill_followup_allowed([rejected], fixed.call, recovering=True)
    assert completed_tool_evidence([rejected, fixed])


@pytest.mark.parametrize("nested", [False, True])
def test_new_code_cannot_repeat_rejected_fixtures_but_valid_repair_can_run(nested):
    from eva.application.tool_followthrough import ToolReview

    checks = [{"a": n, "_expect": {"name": "untrusted"}} for n in (1, 2)]
    failed = {**FAILED, "status": "checks_required"}
    rejected = invocation("first", create(_checks=checks), failed, nested=nested)
    rewritten = invocation("new", {**create(_checks=checks), "python_code": CODE + "\n"}, failed, nested=nested)
    fixed = invocation("fixed", create(), BUILT, nested=nested)
    review = ToolReview(enabled=True)
    assert review.instructions(rejected, [rejected])
    for changed in (invocation("switch", create(_checks=checks), failed, nested=not nested),
                    invocation("rename", {**create(_checks=checks), "capability_id": "renamed"}, failed, nested=nested)):
        assert not skill_followup_allowed([rejected], changed.call)
    assert not review.allows([rejected], rewritten.call)
    assert review.retry_source()
    assert "vóór uitvoering" in review.instructions(rejected, [rejected])[0]
    assert not review.allows([rejected], rewritten.call)
    assert not review.retry_source()
    assert review.allows([rejected], fixed.call)
    assert completed_tool_evidence([rejected, fixed])


@pytest.mark.parametrize("checks", [[CHECKS[0]], [{"a": 9, "_expect_keys": ["answer"]}], "invalid"])
def test_missing_or_invalid_checks_can_be_replaced_without_losing_a_prior_valid_suite(checks):
    rejected = invocation("invalid", create(_checks=checks), {**FAILED, "status": "checks_required"})
    corrected = invocation("correct", create(), BUILT)
    assert skill_followup_allowed([rejected], corrected.call, recovering=True)
    assert completed_tool_evidence([rejected, corrected])
    previous = invocation("first", {**create(), "python_code": CODE.replace("2 *", "3 *")}, FAILED)
    weaker = invocation("weaker", create(_checks=[CHECKS[0], {"a": 1, "_expect": {"answer": 2}}]), BUILT)
    assert not skill_followup_allowed([previous, rejected], weaker.call)
    assert not completed_tool_evidence([previous, rejected, weaker])


READBACK_FAILED = {"ok": False, "installed": False, "promoted": False,
                   "status": "readback_failed", "capability_id": CID}
STORED = {"ok": True, "capability_id": CID, "service_id": "", "python_code": CODE}
INSPECT = request("inspect", params={})


def durable_build(identifier, args, result, *, nested=True, connector=OWNER):
    evidence = invocation(identifier, args, result, connector=connector)
    output = {**evidence.output, "durable": True, "transport": "mcp_gateway"}
    output["proof"]["evidence"]["invocation_request_sha256"] = "b" * 64
    if not nested:
        del output["connector_id"], output["tool_id"]
    return Receipt(evidence.call if nested else Call(identifier, BUILD, args), output)


@pytest.mark.parametrize("nested", [False, True])
def test_private_storage_read_confirms_only_the_code_and_never_completes_the_task(nested):
    from dataclasses import replace

    from tests.application.test_tool_followthrough import TASK, Meter, speak

    first = durable_build("write", create(), READBACK_FAILED, nested=nested)
    read = durable_build("read", INSPECT, STORED, nested=nested)

    class Builder(Meter):
        action_names = (first.call.name,)

        def execute(self, turn, call):
            assert call.call_id not in self.jobs
            self.jobs[call.call_id] = call.name
            return {first.call.call_id: first, read.call.call_id: read}[call.call_id]

    builder = Builder()
    msg = replace(TASK, conversation_id="telegram:1234", text="Maak een verdubbelaar en bereken het dubbele van 7.")
    result, turns = speak(builder, first.call, read.call, "De berekening is klaar!", msg=msg)
    assert list(builder.jobs) == ["write", "read"] and len(turns) == 3
    assert "code teruggelezen" in result.text and "geen gecontroleerde uitkomst" in result.text
    assert not skill_followup_allowed([first], read.call, recovering=True)
    assert skill_gap([first, read]) == SkillGap("uncertain_effect", False)
    assert not completed_tool_evidence([first, read])


def test_inspection_is_scoped_to_one_adjacent_exact_read_and_never_bypasses_the_worker_gate(monkeypatch):
    from eva.application import skill_evidence, skill_sources
    from eva.application.tool_followthrough import ToolReview

    first = durable_build("write", create(), READBACK_FAILED)
    read = durable_build("read", INSPECT, STORED)
    review = ToolReview(True)
    assert "action=inspect" in review.instructions(first, [first])[0]
    decoded = []
    original = skill_sources._request

    def counted(call):
        if call is read.call:
            decoded.append(call)
        return original(call)

    monkeypatch.setattr(skill_sources, "_request", counted)
    monkeypatch.setattr(skill_evidence, "_request", counted)
    assert review.allows([first], read.call)
    assert decoded == [read.call]
    for other in (
        durable_build("read", INSPECT, STORED, nested=False),
        durable_build("read", INSPECT, STORED, connector="configured-catalog-" + "1" * 32),
        durable_build("write", INSPECT, STORED),
        *(durable_build("read", {**INSPECT, **patch}, STORED) for patch in (
            {"action": "create_or_update"}, {"action": "run"}, {"action": "delete"},
            {"capability_id": "elsewhere"}, {"capability_id": CID.upper()},
            {"service_id": "abc"}, {"params_json": '{"a": 7}'}, {"python_code": CODE}, {"unused": True},
        )),
    ):
        assert not review.allows([first], other.call)
    for wrong in (
        invocation("write", create(), READBACK_FAILED),
        durable_build("write", create(), {**READBACK_FAILED, "status": "executor_unavailable"}),
        durable_build("write", create(), {**READBACK_FAILED, "installed": True}),
        durable_build("write", {**create(), "service_id": "abc"}, READBACK_FAILED),
        durable_build("write", {**create(), "python_code": CODE.replace("2 *", "ctx.read() *")}, READBACK_FAILED),
        durable_build("write", {**create(), "params_json": "{}"}, READBACK_FAILED),
    ):
        assert not review.allows([wrong], read.call)
    for history in ([first, first], [first, read], [first, INDEX]):
        assert not review.allows(history, durable_build("again", INSPECT, STORED).call)
    for disabled in (ToolReview(False, gap=review.gap), ToolReview(True, explain=True, gap=review.gap)):
        assert not disabled.allows([first], read.call)


def test_failed_or_untrusted_inspection_never_confirms_missing_or_changed_code():
    from eva.application.tool_followthrough import ToolReview

    first = durable_build("write", create(), READBACK_FAILED)
    corrupt = durable_build("read", INSPECT, STORED)
    proof = corrupt.output["proof"]
    assert isinstance(proof, dict) and isinstance(proof["evidence"], dict)
    proof["evidence"]["observation_sha256"] = "0" * 64
    conflict = durable_build("read", INSPECT, STORED)
    conflict.output["verification_conflict"] = True
    review = ToolReview(True)
    for read in (
        invocation("read", INSPECT, STORED), corrupt, conflict,
        *(durable_build("read", INSPECT, {**STORED, **patch}) for patch in (
            {"status": "not_found"}, {"ok": False}, {"python_code": CODE + " "}, {"service_id": "external"},
            {"truncated": True}, {"capability_id": "another"},
        )),
    ):
        review.instructions(read, [first, read])
        assert not review.storage_notice
        assert review.gap == SkillGap("uncertain_effect", False)


def test_proven_rejection_before_execution_is_not_an_uncertain_effect_message():
    from eva.application.tool_followthrough import ToolReview

    review = ToolReview(True)
    rejected = {"ok": False, "status": "invalid_input"}
    for raw, expected in (("{", True), ("[]", True), ("{}", False)):
        first = durable_build("write", {**create(), "params_json": raw}, rejected)
        review.instructions(first, [first])
        assert ("niet gestart" in review.storage_notice) is expected
        assert not review.allows([first], durable_build("read", INSPECT, STORED).call)

def test_recovery_decodes_each_connector_call_once_including_colliding_ids(monkeypatch):
    from eva.application import skill_evidence as evidence

    reads = []
    decode = evidence._request

    def counted(call):
        reads.append(call.call_id)
        return decode(call)

    monkeypatch.setattr(evidence, "_request", counted)
    history = [invocation("first", request(), FAILED), invocation("first", create(), FAILED)]
    candidate = invocation("again", create(), BUILT)
    assert not skill_followup_allowed(history, candidate.call, recovering=True)
    assert reads == ["first", "first", "again"]
