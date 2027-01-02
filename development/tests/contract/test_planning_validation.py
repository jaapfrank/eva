"""Cross-field planning invariants on the existing versioned wire examples."""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from eva.contracts import canonical_json_bytes
from eva.contracts.planning import (
    ModelAttempt, ModelDecision, OutcomeView, PlannerRequest, PresenceContext,
    PresenceReply, ValidatedPlan,
)


@pytest.fixture(scope="module")
def wire():
    path = Path(__file__).resolve().parents[3] / "deploy/schemas/contracts/contract-corpus-v1.json"
    return {case["caseId"]: case["wireUtf8"] for case in json.loads(path.read_bytes())["cases"]
            if case["expect"] == "accept"}


@pytest.mark.parametrize(("collection", "key", "message"), [
    ("relationships", field, "relationship context must match")
    for field in ("principal_id", "tenant_id", "identity_id")
] + [
    ("valid_consent_grants", field, "consent context must match")
    for field in ("tenant_id", "principal_id", "episode_id", "generation")
])
def test_each_embedded_authority_is_bound_to_the_same_scope(wire, collection, key, message):
    context = json.loads(wire["valid-presence-context"])
    context[collection][0][key] = 2 if key == "generation" else "other"
    with pytest.raises(ValidationError, match=message):
        PresenceContext.model_validate(context)
    context["identity_pack_sha256"] = "0" * 64
    with pytest.raises(ValidationError, match="identity_pack_sha256 must bind"):
        PresenceContext.model_validate(context)


@pytest.mark.parametrize("purpose", ["plan", "document-draft", "reply"])
def test_all_inputs_bind_the_complete_canonical_context(wire, purpose):
    raw = wire["valid-planner-request-" + purpose]
    request = json.loads(raw)
    assert canonical_json_bytes(PlannerRequest.model_validate(request)) == raw.encode()
    request["model_input"]["presence_context"]["token_budget"] += 1
    with pytest.raises(ValidationError, match="context selection hash must bind"):
        PlannerRequest.model_validate(request)


@pytest.mark.parametrize(("model", "case", "field", "key"), [
    (ModelDecision, "valid-model-decision", "actions", "action_id"),
    (ValidatedPlan, "valid-validated-plan", "steps", "step_id"),
])
def test_graph_rejects_duplicate_ids_before_forward_edges(wire, model, case, field, key):
    value = json.loads(wire[case])
    first, = value[field]
    second = {**first, key: "next", "depends_on": [first[key]]}
    value[field].append(second)
    model.model_validate(value)
    first["depends_on"] = ["next"]
    with pytest.raises(ValidationError, match="topologically ordered"):
        model.model_validate(value)
    second[key] = first[key]
    with pytest.raises(ValidationError, match="IDs must be unique"):
        model.model_validate(value)
    first["depends_on"] = []
    second[key], second["depends_on"] = "next", [first[key], first[key]]
    if model is ModelDecision:
        with pytest.raises(ValidationError, match="model action dependencies must be unique"):
            model.model_validate(value)
    else:
        model.model_validate(value)


def test_decision_kind_precedes_graph_errors_and_never_grants_an_effect(wire):
    proposal = json.loads(wire["valid-model-decision"])
    with pytest.raises(ValidationError, match="requires at least one proposed effect"):
        ModelDecision.model_validate({**proposal, "decision": "propose_effect"})
    proposal["actions"].append({**proposal["actions"][0], "kind": "propose_effect"})
    with pytest.raises(ValidationError, match="only read actions"):
        ModelDecision.model_validate(proposal)
    for choice in ("wait", "clarify"):
        with pytest.raises(ValidationError, match=choice + " requires"):
            ModelDecision.model_validate({**proposal, "decision": choice})


def test_revalidation_of_copied_models_keeps_read_and_completion_proof(wire):
    decision = ModelDecision.model_validate_json(wire["valid-model-decision"])
    unknown = decision.actions[0].model_copy(update={"kind": "unknown"})
    with pytest.raises(ValidationError, match="only read actions"):
        ModelDecision.model_validate(decision.model_copy(update={"actions": [unknown]}))
    outcome = OutcomeView.model_validate_json(wire["valid-outcome-view"])
    with pytest.raises(ValidationError, match="requires every step"):
        OutcomeView.model_validate(outcome.model_copy(update={"steps": []}))


@pytest.mark.parametrize(("state", "credential", "response", "usage"), [
    ("reserved", False, False, False), ("budget_exhausted", False, False, False),
    ("dispatch_authorized", True, False, False), ("ambiguous", True, False, True),
    ("responded", True, True, True), ("provider_rejected", True, True, True),
    ("rate_limited", True, True, True),
])
def test_recovery_keeps_unknown_usage_distinct_from_zero(wire, state, credential, response, usage):
    row = json.loads(wire["valid-model-attempt"])
    row.update(state=state, ordinal=2, input_tokens_used=None, output_tokens_used=None,
               provider_cost_euro_micros=None, credential_grant_id="grant" if credential else None,
               response_sha256="1" * 64 if response else None)
    ModelAttempt.model_validate(row)
    for key, value, message in (
        ("purpose", "reply", "ordinal 2 only for plan"),
        ("credential_grant_id", None if credential else "grant", "bind a credential grant"),
        ("response_sha256", None if response else "1" * 64, "response hash presence"),
    ):
        with pytest.raises(ValidationError, match=message):
            ModelAttempt.model_validate({**row, key: value})
    row["input_tokens_used"] = 0
    if usage:
        assert ModelAttempt.model_validate(row).input_tokens_used == 0
    else:
        with pytest.raises(ValidationError, match="cannot claim provider usage"):
            ModelAttempt.model_validate(row)


@pytest.mark.parametrize("status", ["completed", "ambiguous", "blocked", "failed"])
def test_missing_step_proof_is_rejected_at_the_nested_step(wire, status):
    outcome = json.loads(wire["valid-outcome-view"])
    outcome["steps"][0].update(status=status, evidence_refs=[], unresolved_refs=[])
    with pytest.raises(ValidationError) as error:
        OutcomeView.model_validate(outcome)
    assert error.value.errors()[0]["loc"] == ("steps", 0)
    outcome["steps"][0]["status"] = "partial"
    outcome["overall_status"] = "waiting_external"
    OutcomeView.model_validate(outcome)
    with pytest.raises(ValidationError, match="both completed and incomplete work"):
        OutcomeView.model_validate({**outcome, "overall_status": "partially_completed"})


def test_reply_requires_one_source_before_text_checks(wire):
    reply = json.loads(wire["valid-presence-reply"])
    reply["reply_candidate_sha256"] = None
    with pytest.raises(ValidationError, match="exactly one"):
        PresenceReply.model_validate(reply)
    reply["fallback_reason"] = "candidate_absent"
    PresenceReply.model_validate(reply)
    for dash in (chr(0x2013), chr(0x2014)):
        with pytest.raises(ValidationError, match="en or em dashes"):
            PresenceReply.model_validate({**reply, "text": "test" + dash})
