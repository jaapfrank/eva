"""Private repeated failures retain the latest verified decision, never replay the task."""
from dataclasses import replace

import pytest

from eva.adapters.postgres.self_repair import PostgresSelfRepair, current_repair_binding
from eva.application.self_repair import RepairObservation
from eva.bootstrap.runtime_repair_host import handle_host_repair_request
from tests.postgres.test_autonomous_self_repair import (
    NOW, costless_native, database, native_digital, postgres_engine, prepare,
)
from tests.postgres.test_runtime_repair_host import finish, rpc, setup


def _repeat(repair, incident, journal, turn, observation, message):
    another = replace(turn, message_id=message)
    journal.admit(another)
    assert repair.observe(another, observation) == {"incident_id": incident, "created": False, "admitted": False}


@pytest.mark.parametrize("queued", [True, False])
@pytest.mark.parametrize("change", ["stop", "erase", "revoke"])
def test_status_read_checks_the_original_after_a_repeat(native_digital, queued: bool, change: str):
    f, repair, turn, journal, observation = prepare(native_digital, stop_previous=not queued)
    outcome = repair.observe(turn, observation)
    assert outcome is not None
    incident = outcome["incident_id"]
    _repeat(repair, incident, journal, turn, observation, "first-repeat")
    before = repair.timeline.events(incident)
    assert before[-1].event_type == "SELF_REPAIR_EVIDENCE_ADDED"
    assert repair.repeated_status(incident) == ("queued" if queued else "investigating")
    if queued:
        with pytest.raises(ValueError):
            current_repair_binding(f.auth, incident, now=NOW)
    if change == "stop":
        journal.request_turn_stop(turn)
    elif change == "erase":
        journal.erase_message_content(principal_id=turn.principal_id, message_id=turn.message_id,
                                      operation_sha256="c"*64, erased_at=NOW)
    else:
        f.auth.revoke()
    assert repair.repeated_status(incident) is None
    if change != "revoke":
        _repeat(repair, incident, journal, turn, observation, "after-stop")
    assert repair.timeline.events(incident) == before


def _fixture(native_digital, tmp_path):
    f, turn, journal, incident, phase, builder = setup(native_digital, tmp_path)
    root = tmp_path / "source"
    repair = PostgresSelfRepair(f.auth, f.service, clock=lambda: NOW, source_root=root)
    binding = current_repair_binding(f.auth, incident, now=NOW)
    raw = binding["observation"]
    observation = RepairObservation(raw["error_type_sha256"], tuple(
        (frame["path"], frame["function"], frame["source_sha256"]) for frame in raw["frames"]))
    finish(f, builder)
    return f, repair, incident, journal, turn, observation, phase, binding["scope_sha256"]


def test_repeats_keep_host_decision_and_allow_superseded_handoff_to_close(native_digital, tmp_path):
    f, repair, incident, journal, turn, observation, phase, _ = _fixture(native_digital, tmp_path)
    phase()
    finish(f, f.interests.claim_next(tenant_id=turn.tenant_id, installation_id=turn.installation_id, now=NOW))
    for n, (outcome, reason, expected) in enumerate((
        ("blocked", "no_builder", "blocked"),
        ("cancelled", "cancelled", "cancelled"),
        ("baseline_retained", "tie", "retained"),
        ("baseline_retained", "recovered", "recovered"),
    )):
        rpc(f, incident, "record_waiting", outcome=outcome, reason_code=reason, handoff_sha256=str(n)*64)
        _repeat(repair, incident, journal, turn, observation, f"repeat-{n}")
        assert repair.repeated_status(incident) == expected
    (tmp_path / "source/application/example.py").write_text("def example(): return 42\n")
    assert repair.run_once() == "superseded"
    before = repair.timeline.events(incident)
    _repeat(repair, incident, journal, turn, observation, "after-upgrade")
    assert repair.repeated_status(incident) is None
    assert repair.timeline.events(incident) == before


def test_repeat_after_verified_closure_preserves_original_proof(native_digital, tmp_path):
    f, repair, incident, journal, turn, observation, phase, scope = _fixture(native_digital, tmp_path)
    phase("independent_review", candidate_sha256="7"*64, comparison_sha256="8"*64)
    review = f.interests.claim_next(tenant_id=turn.tenant_id, installation_id=turn.installation_id, now=NOW)
    work = finish(f, review)
    proof = dict(target_id="8"*64, candidate_sha256="7"*64, comparison_sha256="8"*64,
        independent_review_sha256="6"*64, application_receipt_sha256="5"*64,
        installed_behavior_sha256="4"*64, review_task_id=work.spec.work_id)
    rpc(f, incident, "close_verified", proof=proof)
    _repeat(repair, incident, journal, turn, observation, "after-close")
    assert repair.repeated_status(incident) is None
    status = handle_host_repair_request({"action": "status", "incident_id": incident, "scope_sha256": scope},
                                       authority=f.auth, service=f.service, store=f.store)
    assert status["proof"] == proof
