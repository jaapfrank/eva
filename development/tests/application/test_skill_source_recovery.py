"""One private source, a renamed field and a local calculation. No external traffic."""
from dataclasses import replace
import json
from unittest.mock import Mock

import pytest

from eva.adapters.connectors.delegated_completion import completed_tool_evidence
from eva.application.conversation import ConversationActionCall as Call, ConversationActionReceipt as Receipt
from eva.application.skill_evidence import SkillGap, skill_followup_allowed, skill_gap
from eva.application.tool_followthrough import ToolReview
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.mcp_plugins import UniversalIntegrationHub, vault_public
from eva.operations.mcp_plugins.common import write_private_json
from tests.application.test_skill_evidence import OWNER, SPECS, ANSWER, invocation, request
from tests.application.test_skill_lifecycle import (
    CHECKS, GOOD, VAULT, LocalSkills, ScriptedCall, ScriptedPhase, call, dialogue, turn,
)

SID = "public_inventory"
QUERY = {"symbol": "ABC"}
V = "7f" * 10
CHANGED = {"ok": False, "status": "public_schema_changed", "service_id": SID,
           "expect_keys": ["a"], "source_version": V}
FRESH = {"ok": True, "status": "verified", "service_id": SID, "data": {"a": 7},
         "public_query_keys": ["symbol"], "expect_keys": ["a"], "http_status": 200}
FIX = {"query": QUERY, "source_version": V, "field_map": {"a": "quantity"}}


def read(key, operation, result, *, nested=False, connector=OWNER, params=None, sid=SID):
    args = {"operation": operation, "service_id": sid, "params_json": json.dumps(params or {"query": QUERY})}
    output = {"status": "verified", "operation_kind": "invoke", "result": result}
    if not nested:
        return Receipt(Call(key, VAULT, args), output)
    spec = SPECS[VAULT]
    token = connector + ":" + spec.configuration_sha256
    action = Call(key, "use_connector_tool", {"tool_id": token, "arguments_json": json.dumps(args)})
    return Receipt(action, {**output, "connector_id": connector, "tool_id": token, "external_state_verified": False,
        "catalog_sha256": spec.execute_catalog_sha256, "tool_configuration_sha256": spec.configuration_sha256,
        "proof": {"evidence": {"source": "mcp_gateway_invocation_response", "external_state_verified": False,
                               "tool_configuration_sha256": spec.configuration_sha256,
                               "observation": result, "observation_sha256": canonical_sha256(result)}}})


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("operation", ["request", " Request "])
def test_recovery_requires_same_query_version_and_fresh_input(nested, operation):
    failure = read("lost", operation, CHANGED, nested=nested)
    history = [failure, read("catalog", "list_public", {"ok": True, "services": []}, nested=nested)]
    stale = invocation("old", request(params={"a": 99}), ANSWER, nested=nested)
    valid = invocation("now", request(), ANSWER, nested=nested)
    assert skill_gap(history) == SkillGap("public_schema_changed", True)
    assert not completed_tool_evidence(history)
    assert not skill_followup_allowed(history, valid.call)
    assert not completed_tool_evidence([*history, valid])
    for change in ({"params": {**FIX, "query": {"symbol": "XYZ"}}},
                   {"params": {**FIX, "source_version": "0"*20}}, {"sid": "public_other"},
                   {"nested": not nested}, *([{"connector": OWNER[:-1]+"1"}] if nested else [])):
        options = {"params": FIX, "nested": nested, **change}
        wrong = read("wrong", "repair_public", FRESH, **options)
        assert not skill_followup_allowed(history, wrong.call)
        assert not completed_tool_evidence([*history, wrong, valid])
    restored = read("fix", "repair_public", FRESH, params=FIX, nested=nested)
    assert skill_followup_allowed(history, restored.call, recovering=True)
    history.append(restored)
    assert skill_gap(history) is None
    assert not skill_followup_allowed(history, stale.call)
    assert not completed_tool_evidence([*history, stale])
    assert skill_followup_allowed(history, valid.call)
    assert completed_tool_evidence([*history, valid])


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("reason", ["invalid_public_connection", "public_access_denied", "needs_credentials", "service_id_in_use"])
def test_failed_source_is_not_forgotten_by_unrelated_success(reason, nested):
    failed = read("first", "request", {"ok": False, "status": reason}, nested=nested)
    unrelated = read("different", "request", {**FRESH, "service_id": "public_other"},
                     nested=nested, sid="public_other")
    calc = invocation("calc", request(), ANSWER, nested=nested)
    assert not skill_followup_allowed([failed], calc.call)
    assert not completed_tool_evidence([failed, unrelated, calc])
    assert skill_gap([failed]) == SkillGap("public_source_unverified", False)


@pytest.mark.parametrize("nested", [False, True])
def test_one_confirmed_failed_public_setup_may_be_corrected_at_the_same_endpoint(nested):
    params = {"url": "https://warehouse.example.org/current", "query": QUERY, "expect_keys": ["missing"]}
    failure = {"ok": False, "status": "invalid_public_connection"}
    first = read("init", "connect_public", failure, params=params, nested=nested)
    params = dict(params, expect_keys=["a"])
    second = read("next", "connect_public", FRESH, params=params, nested=nested)
    assert skill_gap([first]) == SkillGap("public_connection_retry", True)
    assert skill_followup_allowed([first], second.call, recovering=True)
    assert skill_gap([first, second]) is None
    for changes in ({"url": "https://other.example.org/current"}, {"query": {"symbol": "XYZ"}}):
        wrong = read("changed", "connect_public", FRESH, params={**params, **changes}, nested=nested)
        assert not skill_followup_allowed([first], wrong.call)
        assert not completed_tool_evidence([first, wrong])
    failed = read("again", "connect_public", failure, params=params, nested=nested)
    assert not skill_followup_allowed([first, failed], second.call)
    assert not skill_followup_allowed([first], read("ordinary", "request", FRESH, nested=nested).call)
    for reason in ("needs_credentials", "service_id_in_use", "public_access_denied"):
        denied = read("no", "connect_public", dict(failure, status=reason), params=params, nested=nested)
        assert not skill_followup_allowed([denied], second.call)


def test_repaired_proof_and_field_values_must_be_current():
    broken = read("lost", "request", CHANGED, nested=True)
    ok = read("fix", "repair_public", FRESH, nested=True, params=FIX)
    changed = replace(ok, output={**ok.output, "result": {**FRESH, "data": {"a": 19}}})
    assert not completed_tool_evidence([broken, changed])
    stale = invocation("run", request(params={"a": 19}), ANSWER, nested=False)
    readback = read("read", "request", FRESH)
    assert not ToolReview(True).allows([readback], stale.call)
    assert not skill_followup_allowed([readback], stale.call)
    assert not completed_tool_evidence([readback, stale])


@pytest.mark.parametrize("nested", [False, True])
def test_rejected_stale_calculation_stays_pending_until_new_execution(nested):
    from eva.application.conversation import ConversationModelResult
    review = ToolReview(True)
    source = read("fresh", "request", FRESH, nested=nested)
    stale = invocation("run", request(params={"a": 19}), ANSWER, nested=nested)
    assert not review.allows([source], stale.call) and review.retry_source()
    review.instructions(source, [source])
    assert review.gap == SkillGap("public_current_required", True)
    draft = ConversationModelResult("Die eerdere uitkomst klopt.", "fixture")
    assert review.assess(draft, source, [source], ("build_and_run_capability",), published=0) is None
    assert not review.allows([source], invocation("other", request(cid="unrelated"), ANSWER, nested=nested).call)
    done = invocation("corrected", request(), ANSWER, nested=nested)
    assert review.allows([source], done.call)
    review.instructions(done, [source, done])
    assert review.gap is None


def test_renamed_source_keeps_working_skill_and_refreshes_after_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_PROCEDURE_EXECUTION_CLIENT_FILE", raising=False)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "work/model-providers"))
    monkeypatch.setattr(UniversalIntegrationHub, "public_authorize", Mock(), raising=False)
    write_private_json(tmp_path / "private/mcp-owner-mandate.json",
                       {"contract": "OwnerConnectorMandate/v1", "enabled": True, "public_https": True})
    wire = Mock()
    response = wire.getresponse.return_value
    response.status, response.length = 200, 0
    response.getheader.side_effect = lambda name: "application/json" if name == "Content-Type" else None
    response.read.side_effect = [b'{"units":19}', b'{"quantity":22}', b'{"quantity":22}', b'{"quantity":31}']
    monkeypatch.setattr(vault_public, "_PublicConnection", Mock(return_value=wire))

    def remote(key, operation, params):
        return ScriptedPhase.deferred(ScriptedCall(key, VAULT, {
            "service_id": SID, "operation": operation, "params_json": json.dumps(params)}))

    source = replace(turn(text="Bereken dozen bij 3 stuks per doos."), conversation_id="dashboard:fixture")
    actions = LocalSkills(tmp_path)
    dialogue(tmp_path, actions, source,
        remote("start", "connect_public", {"url": "https://warehouse.example.org/current",
                                           "query": QUERY, "expect_keys": ["units"]}),
        call("initial", "create_or_update", {"units": 19, "size": 3, "_checks": CHECKS}, GOOD),
        ScriptedPhase.text("Zeven dozen."))
    original = actions.receipts[-1].output["result"]["code_sha256"]
    from eva.application.skill_guidance import SkillInputHint
    from eva.operations.mcp_plugins.skill_hints import skill_context
    task = replace(source, text=f"Bereken met de dozenteller de voorraad van {SID}.")
    assert isinstance(skill_context(actions.hub.capabilities_dir, task), SkillInputHint)
    assert skill_context(actions.hub.capabilities_dir, replace(task, text=task.text + " unknown_skill")) is None
    saved = actions.hub._load_service_cfg(SID)
    version = vault_public._version(saved, QUERY)
    second = LocalSkills(tmp_path)
    reply, requests = dialogue(tmp_path, second, replace(source, text="Nu heet units quantity. Hoeveel nu?",
                                                        message_id="next"),
        remote("changed", "request", {"query": QUERY}),
        call("premature", "run", {"units": 19, "size": 3}),
        remote("repair", "repair_public", {"query": QUERY, "field_map": {"units": "quantity"},
                                            "source_version": version}),
        call("current", "run", {"units": 22, "size": 3}),
        ScriptedPhase.text("Acht dozen."))
    assert "repair_public" in (requests[1].instructions or "") and reply.text == "Acht dozen."
    missing, repaired, calculated = [r.output["result"] for r in second.receipts]
    assert missing["status"] == "public_schema_changed" and "data" not in missing
    assert repaired["data"] == {"units": 22} and calculated["output"] == {"boxes": 8}
    assert calculated["code_sha256"] == original and skill_gap(second.receipts) is None
    third = LocalSkills(tmp_path)
    dialogue(tmp_path, third, replace(source, message_id="last"),
             remote("refresh", "request", {"query": QUERY}),
             call("stale", "run", {"units": 22, "size": 3}),
             call("fresh", "run", {"units": 31, "size": 3}), ScriptedPhase.text("Elf dozen."))
    updated, result = [r.output["result"] for r in third.receipts]
    assert updated["data"] == {"units": 31} and result["output"] == {"boxes": 11}
    assert result["code_sha256"] == original and wire.request.call_count == 4
    assert "ABC" not in third.hub.services_file.read_text()

    # A new algorithm passes its own examples but rounds a previous case down.
    # After the source changes back, only the previous verified version may run.
    response.read.side_effect = [b'{"units":16}', b'{"quantity":14}']
    candidate = GOOD.replace("return ", "if params['units'] == 7: return {'boxes': 2}\n    return ")
    extra = [{"units": n, "size": 3, "_expect": {"boxes": 4}} for n in (10, 11)]
    fourth = LocalSkills(tmp_path)
    dialogue(tmp_path, fourth, replace(source, message_id="return"),
             remote("restored", "request", {"query": QUERY}),
             call("alternative", "create_or_update", {"units": 16, "size": 3, "_checks": extra}, candidate),
             ScriptedPhase.text("Zes dozen."))
    live, retained = [r.output["result"] for r in fourth.receipts]
    assert live["data"] == {"units": 16} and retained["status"] == "reused_existing"
    assert retained["code_sha256"] == original and retained["output"] == {"boxes": 6}
    fifth = LocalSkills(tmp_path)
    dialogue(tmp_path, fifth, replace(source, message_id="subsequent"),
             remote("again", "request", {"query": QUERY}),
             call("verified", "run", {"units": 14, "size": 3}), ScriptedPhase.text("Vijf dozen."))
    latest = fifth.receipts[-1].output["result"]
    assert latest["code_sha256"] == original and latest["output"] == {"boxes": 5}
    assert wire.request.call_count == 6


def test_repairing_one_query_does_not_close_another_on_the_same_service():
    other = {"symbol": "XYZ"}
    history = [
        read("a", "request", CHANGED),
        read("b", "request", CHANGED, params={"query": other}),
        read("fix-a", "repair_public", FRESH, params=FIX),
    ]
    assert skill_gap(history) == SkillGap("public_schema_changed", True)
    duplicate = read("repeat", "repair_public", FRESH, params=FIX)
    assert not skill_followup_allowed(history, duplicate.call)
    second = read("fix-b", "repair_public", FRESH, params=dict(FIX, query=other))
    assert skill_followup_allowed(history, second.call)
    assert skill_gap([*history, second]) is None


@pytest.mark.parametrize("flag", [0, None, "false"])
def test_public_retry_requires_literal_false_from_host(flag):
    params = {"url": "https://warehouse.example.org/current", "query": QUERY, "expect_keys": ["a"]}
    failure = read("init", "connect_public", {"ok": flag, "status": "invalid_public_connection"}, params=params)
    assert skill_gap([failure]) == SkillGap("public_source_unverified", False)
