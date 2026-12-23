"""One private request is one independent example. Never replay a real service."""
from datetime import datetime, UTC
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.dialects.postgresql import dialect

from eva.adapters.connectors.delegated_completion import completed_tool_evidence
from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionReceipt as Receipt, LivingConversation,
)
from eva.application.outcome_learning import Case, empty, service_case, validated_evolution
from eva.bootstrap.outcome_replay import _observations
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.aide2_decisions import decision_for, owner_report, scope_key, update
from tests.application.test_contact_model import Actions, IDENTITY, Model, turn, _Memory


def failure(group=None, field="ok"):
    return Case("service", True, (field,), group=group)


def test_one_turn_cannot_supply_both_training_and_test_or_multiple_votes():
    assert validated_evolution([failure(4)] * 10, empty())[0] == empty()
    rows = [failure(4), failure(3), failure(4), failure(2), failure(4)]
    assert validated_evolution(rows, empty())[0] == empty()
    # Despite three successes on unseen rows, those rows come from only one request.
    rows = [failure(4), Case("service", False, group=3), failure(4), failure(4), failure(2), failure(1)]
    assert validated_evolution(rows, empty()) == (empty(), 1, 1, 4, 1, 4)


def test_query_projects_request_groups_without_retaining_identifiers():
    payload: JsonValue = {"data": {"proof": {"evidence": {"observation": {"ok": False}}}}}
    conn = Mock()
    conn.execute.return_value = [SimpleNamespace(
        source_message=key, payload=payload, payload_sha256=bytes.fromhex(canonical_sha256(payload)),
    ) for key in ("first", "second", "first")]
    owner = SimpleNamespace(_scope=SimpleNamespace(tenant_id="t", installation_id="i"))
    rows = _observations(conn, owner, {"p"}, datetime.now(UTC), {("p", "c", "m")})
    stmt = conn.execute.call_args.args[0]
    assert "AS source_message" in str(stmt.compile(dialect=dialect()))
    assert rows == [failure(0), failure(1), failure(0)]


def test_only_independently_proven_rules_are_added_to_a_supported_reference():
    reference = {"fields": ["returncode"], "pressure": []}
    rows = [failure(), failure(), failure(), failure(), failure(field="status"), failure(field="status"),
            failure(field="returncode"), failure(field="returncode")]
    selected, *scores = validated_evolution(rows, reference)
    assert reference == {"fields": ["returncode"], "pressure": []}
    assert selected == {"fields": ["ok", "returncode"], "pressure": []}
    assert scores == [2, 6, 2, 0, 2]
    assert validated_evolution(rows, selected) == (selected, 6, 6, 2, 2, 2)
    assert validated_evolution([], selected) == (empty(), 0, 0, 0, 0, 0)


@pytest.mark.parametrize(("new", "before", "after"), [
    ([(False, 3), (False, 4)], 2, 2),  # tie
    ([(True, 16), (False, 6)], 1, 2),  # a single independent win
    ([(False, 16), (False, 11)], 2, 0),  # would interrupt successful work
])
def test_pressure_never_trains_on_recent_completions(new, before, after):
    training = [(False, 6), (False, 8), (True, 14), (True, 15)]
    rows = [Case("work", failed, calls=used, limit=20) for failed, used in [*new, *training]]
    assert validated_evolution(rows, empty()) == (empty(), 2 + before, 2 + before, 2, before, after)


def test_pressure_with_new_success_is_withdrawn_and_distinct_budgets_are_isolated():
    history = [(True, 17), (True, 16), (False, 6), (False, 8), (True, 14), (True, 15)]
    rows = [Case("work", failed, calls=used, limit=20) for failed, used in history]
    rows.extend([Case("work", False, calls=24, limit=30)] * 2)
    policy, *scores = validated_evolution(rows, empty())
    assert policy == {"fields": [], "pressure": [[20, 9]]} and scores == [4, 8, 4, 2, 4]
    rows.insert(0, Case("work", False, calls=17, limit=20))
    assert validated_evolution(rows, policy) == (empty(), 5, 5, 4, 3, 3)


def test_promotion_reports_selected_program_without_other_rejected_proposal():
    service = [failure()] * 4
    work = [Case("work", failed, calls=used, limit=20) for failed, used in [
        (False, 16), (False, 11), (False, 6), (False, 8), (True, 14), (True, 15),
    ]]
    policy, *scores = validated_evolution(service + work, empty())
    assert policy == {"fields": ["ok"], "pressure": []}
    # The pressure regression would have lowered the reported holdout score to two.
    assert scores == [4, 8, 4, 2, 4]


class ReadOnlyFixture(Actions):
    action_names = ("use_connector_tool", "use_vault_service")

    def contact_reply_allowed(self, turn, receipt):
        return receipt.call.name == "use_connector_tool" and receipt.output["status"] == "verified"

    def __init__(self):
        super().__init__()
        self.receipts = []
        self.unwanted = 0

    def memory_query_hints(self, turn):
        return ()

    def execute_step(self, turn, call, *, step_index):
        assert step_index == 1
        return self.execute(turn, call)

    def execute(self, turn, call):
        result: JsonValue
        if call.name == "use_connector_tool" and call.arguments == {"tool_id": "sample_recent_read"}:
            result = {"ok": False}
        elif call.name == "use_vault_service" and call.arguments == {"operation": "read"}:
            result = {"ok": True, "degrees": 18}
        else:
            self.unwanted += 1
            result = {"ok": False}
        receipt = Receipt(call, {"status": "verified", "result": result})
        self.receipts.append(receipt)
        return receipt


def _measure(message, question):
    # Both versions receive identical tools and identical model doubles. Only
    # LivingConversation can change which model sees a rejected contact read.
    def contact(request, context):
        if context["completed_action"] is not None:
            return "Geen recente meting gevonden."
        if request.text == "Lees dan de meter zelf uit.":
            return Call("direct", "use_vault_service", {"operation": "read"})
        return Call("recent", "use_connector_tool", {"tool_id": "sample_recent_read"})

    def work(request, context):
        result = context["completed_action"].output["result"]
        if result["ok"] is False:
            return Call("direct", "use_vault_service", {"operation": "read"})
        return f'{result["degrees"]} graden.'

    service = ReadOnlyFixture()
    flow = LivingConversation(_Memory(), Model(work), IDENTITY, service, contact_model=Model(contact),
                              outcome_advisor=decision_for)
    start = perf_counter_ns()
    reply = flow.respond(turn(message, question))
    elapsed = perf_counter_ns() - start
    first = reply.text == "18 graden." and completed_tool_evidence(service.receipts)
    corrections = 0
    if not first:
        reply = flow.respond(turn(message + "-followup", "Lees dan de meter zelf uit."))
        corrections += 1
    goal = reply.text == "18 graden." and completed_tool_evidence(service.receipts)
    return ({"first_reply_ns": elapsed, "first_pass": int(first), "goals": int(goal),
             "corrections": corrections, "unwanted": service.unwanted}, service.receipts)


def test_later_rephrased_request_against_frozen_reference(tmp_path, monkeypatch, record_property):
    current = turn()
    scopes = [scope_key(current.tenant_id, current.installation_id, current.principal_id)]
    baseline, candidate = tmp_path / "baseline", tmp_path / "candidate"
    for directory in (baseline, candidate):
        directory.mkdir(mode=0o700)
    engine = Mock()
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(baseline))
    rows = []
    for i, question in enumerate(("Hoe warm is het hier?", "Wat meet de thermometer?",
                                  "Lees de temperatuur af.", "Hoeveel graden geeft de meter aan?")):
        result, receipts = _measure(f"example-{i}", question)
        assert not result["first_pass"] and result["corrections"] == 1
        failed = service_case(receipts[0].output["result"])
        assert failed is not None
        rows.insert(0, failed)
        if i == 0:
            update(engine, baseline, scopes, rows, 0, datetime.now(UTC))
    update(engine, candidate, scopes, rows, 0, datetime.now(UTC))
    question = "Welke temperatuur gaf de proefmeter zojuist aan?"
    for directory, expected_first in ((baseline, 0), (candidate, 1), (baseline, 0)):
        monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(directory))
        result, _ = _measure("fresh", question)
        record_property(directory.name, result)
        assert result["first_reply_ns"] > 0
        assert result["first_pass"] == expected_first and result["corrections"] == 1 - expected_first
        assert result["goals"] == 1 and result["unwanted"] == 0
    baseline_window = owner_report(baseline)["impact"][0]
    candidate_window = owner_report(candidate)["impact"][0]
    assert baseline_window["opportunities"] == 0 and baseline_window["version"] != candidate_window["version"]
    assert [candidate_window[k] for k in ("opportunities", "advised", "changed", "verified")] == [1, 1, 1, 1]
