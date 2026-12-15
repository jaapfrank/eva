"""Private, aggregate measurement on the existing decision and conversation path."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, UTC
import json
from unittest.mock import Mock

import pytest

from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionReceipt as Receipt,
    LivingConversation, RecentConversationMessage,
)
from eva.application.outcome_learning import Case, empty, evolve, validated_evolution
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.aide2_decisions import decision_for, owner_report, scope_key, update
from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
from tests.application.test_contact_model import Actions, IDENTITY, Model, turn, _Memory
from tests.application.test_outcome_learning import validated_cases, receipt


class MeasuredActions(Actions):
    def memory_query_hints(self, turn):
        return ()


def scopes():
    user = turn()
    return [scope_key(user.tenant_id, user.installation_id, user.principal_id)]


@pytest.fixture
def ready(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    update(Mock(), tmp_path, scopes(), validated_cases(), 0, datetime.now(UTC))
    return tmp_path


def current(path):
    return owner_report(path, scopes=scopes())["impact"][0]


def matched():
    user = turn(text="Ik bedoelde de andere privébron.")
    recent = (RecentConversationMessage("assistant", "Vorige keuze", user.occurred_at),)
    return user, recent


def measure():
    user, recent = matched()
    advice, trace = decision_for(user, None, recent)
    assert advice and trace is not None
    return trace


def test_null_zero_and_bypassed_are_distinct(ready):
    assert not owner_report(ready, scopes=["other"])
    assert current(ready)["opportunities"] == 0
    trace = measure()
    assert current(ready)["pending"] == 1
    trace.bypass()
    trace.bypass()
    trace.advised(changed=True)
    stats = current(ready)
    assert [stats[k] for k in ("opportunities", "bypassed", "pending", "advised")] == [1, 1, 0, 0]
    assert not decision_for(turn(principal="else"), receipt({"ok": False}))[0]
    guest = replace(turn(), conversation_id="household:guest:test")
    assert decision_for(guest, receipt({"ok": False})) == ((), None)
    assert current(ready) == stats
    assert "privébron" not in next(ready.glob("*.json")).read_text()


def test_explicit_command_is_not_model_advice(ready):
    class Explicit(MeasuredActions):
        def select_explicit_command(self, user, available):
            return Call("one", "inspect_item", {})

        def explicit_command_result(self, user, completed):
            return "Waarde gecontroleerd."

        def reply_guard(self, user, receipts):
            return lambda text: text

    fail = Model(lambda *_: pytest.fail("A direct action must not run the model"))
    flow = LivingConversation(_Memory(), fail, IDENTITY, Explicit(), contact_model=fail,
                              outcome_advisor=decision_for)
    assert flow.respond(*matched()).text == "Waarde gecontroleerd."
    assert current(ready)["bypassed"] == 1 and not owner_report(ready)["uses"]


def test_interrupted_model_and_normal_reply_do_not_invent_proof(ready):
    def interrupted(*args):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        LivingConversation(_Memory(), Model(interrupted), IDENTITY, MeasuredActions(),
                           outcome_advisor=decision_for).respond(*matched())
    work = Model(lambda *_: "Een antwoord.")
    LivingConversation(_Memory(), work, IDENTITY, MeasuredActions(), contact_model=work,
                       outcome_advisor=decision_for).respond(*matched())
    stats = current(ready)
    assert [stats[k] for k in ("opportunities", "pending", "advised", "changed", "unchanged")] == [2, 1, 1, 0, 1]
    assert stats["verified"] == stats["unchanged_verified"] == 0


@pytest.mark.parametrize(("output", "name", "expected"), [
    ({"status": "verified", "result": {"success": True}}, "inspect_item", "verified"),
    ({"status": "verified", "proof": {"evidence": {"observation": {"ok": True}}}}, "inspect_item", "verified"),
    ({"status": "verified", "result": {"ok": False}}, "inspect_item", "failed"),
    ({"status": "verified", "result": {"ok": True}, "operation_result": {"isError": True}}, "inspect_item", "failed"),
    ({"status": "verified", "acceptance_message": "Ja", "result": {"ok": True}}, "start_digital_work", None),
    ({"status": "verified"}, "inspect_item", None),
    ({"status": "verified", "result": {"ok": True}}, "discover_tools", None),
    ({"status": "verified", "external_state_verified": False, "result": {"ok": True}}, "inspect_item", None),
    ({"status": "verified", "external_state_verified": False, "result": {"success": False}},
     "home_assistant_api_request", "failed"),
    ({"status": "verified", "external_state_verified": False, "result": {"ok": False}},
     "use_connector_tool", "failed"),
    ({"status": "verified", "external_state_verified": False, "source": "stored_connector_result",
      "result": {"ok": False}}, "use_connector_tool", None),
    ({"status": "timed_out", "result": {"ok": True}}, "inspect_item", None),
])
def test_one_exact_next_step_only(ready, output, name, expected):
    trace = measure()
    trace.advised(changed=False)
    call = Call("one", name, {})
    trace.result(call, Receipt(call, output))
    trace.result(call, Receipt(call, {"status": "verified", "result": {"ok": True}}))
    stats = current(ready)
    assert stats["unchanged"] == 1
    assert stats["unchanged_verified"] == int(expected == "verified")
    assert stats["unchanged_failed"] == int(expected == "failed")
    assert stats["verified"] == stats["failed"] == 0


def test_late_result_bound_to_old_rule_or_discarded_on_revocation(ready):
    trace = measure()
    trace.advised(changed=True)
    previous = current(ready)
    now = datetime.now(UTC)
    update(Mock(), ready, scopes(), [], 0, now)
    proof = receipt({"ok": True})
    trace.result(proof.call, proof)
    active, old = owner_report(ready)["impact"]
    assert active["opportunities"] == 0 and active["version"] != previous["version"]
    assert old["verified"] == 1 and old["version"] == previous["version"]
    update(Mock(), ready, scopes(), validated_cases(), 0, datetime.now(UTC))
    trace = measure()
    update(Mock(), ready, ["another-scope"], validated_cases(), 0, datetime.now(UTC))
    trace.advised(changed=True)
    assert not owner_report(ready, scopes=scopes())
    assert len(owner_report(ready)["impact"]) == 1
    assert not owner_report(ready)["uses"]


def test_concurrent_measurements_survive_refresh_and_gap_starts_new_window(ready):
    def step(i):
        trace = measure()
        trace.advised(changed=bool(i % 2))
        value = receipt({"ok": True})
        trace.result(value.call, value)
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(step, range(16)))
    now = datetime.now(UTC)
    update(Mock(), ready, scopes(), validated_cases(), 0, now)
    row = current(ready)
    assert row["advised"] == 16 and row["verified"] == row["unchanged_verified"] == 8
    for i in range(1, 6):
        update(Mock(), ready, scopes(), validated_cases(), 0, now + timedelta(hours=i))
    assert len(owner_report(ready)["impact"]) == 4 and not current(ready)["opportunities"]
    assert current(ready)["version"] == row["version"]


def test_incompatible_or_legacy_metrics_are_not_zero(ready):
    path = next(ready.glob("*.json"))
    doc = json.loads(path.read_text())
    for impact in ([dict(current(ready), changed=9)], [dict(current(ready), text="sensitive")], None):
        doc.pop("sha256")
        doc["impact"] = impact
        doc["sha256"] = canonical_sha256(doc)
        path.write_text(json.dumps(doc))
        assert owner_report(ready)["impact"] == []


def test_selected_program_matches_engine_on_different_evidence(tmp_path):
    engine = Aide2SelfEvolutionEngine(runtime_root=tmp_path)
    examples = validated_cases()
    update(engine, engine.mp_dir, scopes(), examples, 0, datetime.now(UTC))
    # A lower absolute score on a different suite must not mask a proven gain.
    extra = [Case("clarification", True, ("dispute",))] * 4
    rows = [Case("service", True, ("returncode",)), *extra, *examples]
    update(engine, engine.mp_dir, scopes(), rows, 0, datetime.now(UTC))
    tree = json.loads(engine.state_file.read_text())["trees"]["core_outcome_decisions"]
    assert len(tree["nodes"]) == 2
    latest = tree["nodes"][-1]
    assert tree["best_node_id"] == latest["node_id"]
    assert latest["candidate_sha256"] == current(engine.mp_dir)["version"]
    assert tree["best_score"] < tree["nodes"][0]["score"]

def test_resumes_do_not_prove_a_rule_or_retain_it_after_evidence_expires():
    rows = [Case("work", True, calls=n, limit=20, group=0) for n in (16, 15, 14, 13)]
    successes = [Case("work", False, calls=n, limit=20, group=n) for n in (6, 8)]
    old = {"fields": [], "pressure": [[20, 9]]}
    for ref in (old, empty()):
        assert validated_evolution(rows + successes, ref)[0] == empty()
        assert evolve(rows + successes, ref)[0] == empty()
    failures = [Case("work", True, calls=n, limit=20, group=n) for n in (16, 15, 14, 13)]
    assert validated_evolution(failures + successes, empty())[0] == old
    assert validated_evolution(failures + [successes[0]] * 3, old)[0] == empty()
