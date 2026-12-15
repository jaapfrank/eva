"""Learn from typed outcomes, never replay a private request or grant a tool."""
from datetime import datetime, timedelta, UTC
import json
from unittest.mock import Mock

import pytest

from eva.application.outcome_learning import (
    Case, empty, evolve, negative_fields, predict, service_case, receipt_failures, valid,
)
from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionReceipt as Receipt,
    LivingConversation, RecentConversationMessage,
)
from eva.adapters.connectors.delegated_completion import completed_tool_evidence
from eva.operations.aide2_decisions import decision_for, owner_report, scope_key, update
from tests.application.test_contact_model import Actions, IDENTITY, Model, turn, _Memory


def receipt(result, name="use_vault_service"):
    return Receipt(Call("request", name, {}), {"status": "verified", "result": result})


def cases():
    return [Case("service", False), Case("service", True, ("ok",)), Case("service", True, ("ok",)),
            Case("clarification", True, ("rephrase",)), Case("clarification", True, ("rephrase",)),
            *[Case("work", n > 12, calls=n, limit=31) for n in (10, 12, 24, 25)]]


def test_policy_replay_and_identical_reference():
    rows = cases()
    policy, before, after = evolve(rows, empty())
    assert before == 3 and after == 9
    assert policy == {"fields": ["ok", "rephrase"], "pressure": [[31, 13]]}
    assert evolve(rows, policy) == (policy, after, after)
    assert not predict(Case("work", False, calls=25, limit=35), policy)
    assert evolve([Case("service", True, ("ok",))], empty())[0] == empty()
    assert not valid({"fields": ["external action"], "pressure": []})
    assert not valid({"fields": [], "pressure": [[9, 15]]})


def test_pressure_must_preserve_successes_and_require_repeated_examples():
    rows = [Case("work", state, calls=n, limit=31) for state, n in (
        (True, 6), (True, 12), (False, 13), (True, 15), (False, 11))]
    assert evolve(rows, empty())[0] == empty()


@pytest.mark.parametrize("negative", [
    {"ok": False}, {"success": False}, {"status": "failed"}, {"isError": True}, {"returncode": 2},
])
def test_transport_success_does_not_finish_failed_work(negative):
    failed = receipt(negative)
    sample = service_case(negative)
    assert sample is not None and sample.negative
    assert not completed_tool_evidence([failed])
    assert not completed_tool_evidence([failed, receipt({"ok": True}, "discover_tools")])
    assert completed_tool_evidence([failed, receipt({"ok": True})])
    assert not completed_tool_evidence([receipt({"ok": True}), failed])


def test_provider_prose_cannot_set_policy():
    assert not negative_fields({"ok": "false", "status": ["failed"], "returncode": True})
    assert service_case({"answer": "error"}) is None
    r = Receipt(Call("id", "use_connector_tool", {}), {"status": "verified",
        "proof": {"evidence": {"observation": {"ok": False, "error": "private text"}}}})
    assert receipt_failures(r) == ("ok",)


def validated_cases():
    # Earlier failures build the rules. Separate later failures must confirm each.
    return ([Case("service", True, ("ok",))] * 2 + [Case("clarification", True, ("rephrase",))] * 2
            + [Case("work", True, calls=n, limit=31) for n in (23, 26)] + cases())


@pytest.fixture
def learned(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    current = turn()
    scope = scope_key(current.tenant_id, current.installation_id, current.principal_id)
    engine = Mock()
    now = datetime.now(UTC)
    examples = validated_cases()
    for _ in range(2):
        report = update(engine, tmp_path, [scope], examples, 1, now)
        assert report["before"] == 3 and report["after"] == 15
        assert (report["holdout_count"], report["holdout_before"], report["holdout_after"]) == (6, 0, 6)
    engine.record_aide2_node.assert_called_once()
    return tmp_path


def test_later_application_reaches_real_model_context_and_counts_only_use(learned):
    class Service(Actions):
        action_names = ("use_vault_service",)

        def memory_query_hints(self, turn):
            return ()

        def execute(self, turn, call):
            return Receipt(call, {"status": "verified", "result": {"ok": False, "text": "PRIVATE_VALUE"}})

    contact = Model(lambda *_: Call("call", "use_vault_service", {}))
    work = Model(lambda *_: "Resultaat ontbreekt.")
    flow = LivingConversation(_Memory(), work, IDENTITY, Service(), contact_model=contact, outcome_advisor=decision_for)
    assert flow.respond(turn()).text == "Resultaat ontbreekt."
    assert any("Dienstfout" in text for text in work.calls[-1][1]["self_context"])
    assert owner_report(learned)["uses"] == 1
    assert "PRIVATE_VALUE" not in (learned / "aide2-decisions-v1.json").read_text()


def test_feedback_is_scoped_recent_and_never_acts_as_permission(learned):
    current = turn(text="Ik bedoelde de andere.")
    latest = RecentConversationMessage("assistant", "Welke?", current.occurred_at)
    assert decision_for(current, None, (latest,))[0]
    assert not decision_for(turn(text="Nee."), None, (latest,))[0]
    assert not decision_for(current, None, ())[0]
    assert not decision_for(turn(principal="else"), receipt({"ok": False}))[0]
    assert not decision_for(current, receipt({"ok": True}), calls=12, limit=31)[0]
    assert decision_for(current, receipt({"ok": True}), calls=13, limit=31)[0]
    assert owner_report(learned)["uses"] == 0


def test_corrupt_or_expired_program_is_inert(learned):
    path = learned / "aide2-decisions-v1.json"
    d = json.loads(path.read_text())
    d["program"]["fields"] = ["other"]
    path.write_text(json.dumps(d))
    assert not decision_for(turn(), receipt({"ok": False}))[0]
    update(Mock(), learned, d["scopes"], validated_cases(), 0, datetime.now(UTC) - timedelta(hours=2))
    assert not decision_for(turn(), receipt({"ok": False}))[0]


def test_erased_evidence_retires_rules_and_new_success_withdraws_early_pressure():
    policy, _, _ = evolve(cases(), empty())
    assert evolve([], policy) == (empty(), 0, 0)
    changed, _, _ = evolve([*cases(), Case("work", False, calls=25, limit=31)], policy)
    assert changed["pressure"] == []


def test_inventory_does_not_clear_failed_service_result():
    failed = receipt({"ok": False})
    overview = receipt({"items": []}, "read_home_assistant_inventory")
    assert not completed_tool_evidence([failed, overview])
    assert completed_tool_evidence([failed, overview, receipt({"ok": True})])
