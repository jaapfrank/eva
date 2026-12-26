"""Reproduce an observed synthetic fault without exposing conversation content."""
from dataclasses import replace
import hashlib
import os
import runpy

import pytest

from eva.adapters.postgres.self_repair import current_repair_binding
from eva.application.self_repair import RepairObservation
from eva.operations.runtime_repair_evaluation import validate_repair_candidate
from eva.operations.runtime_repair_target import local_repair_target
from tests.operations.test_runtime_repair_evaluation import BASELINE, PATH, comparison_for
from tests.postgres.test_autonomous_self_repair import (
    NOW, costless_native, database, native_digital, postgres_engine, prepare,
)


def _observe(root, private_text):
    behavior = runpy.run_path(str(root / PATH))["product_behavior"]
    with pytest.raises(AttributeError) as caught:
        behavior(None)
    caught.value.add_note(private_text)
    return RepairObservation.from_error(caught.value, source_root=root)


@pytest.fixture
def observed_target(native_digital, tmp_path):
    f, repair, turn, journal, _ = prepare(native_digital)
    root = tmp_path / "source"
    source = root / PATH
    source.parent.mkdir(parents=True)
    source.write_bytes(BASELINE.encode())
    observation = _observe(root, turn.text)
    assert observation.frames == ((PATH, "product_behavior:2", hashlib.sha256(source.read_bytes()).hexdigest()),)
    first = repair.observe(turn, observation)
    assert first and first["created"] and first["admitted"]
    incident = first["incident_id"]
    binding = current_repair_binding(f.auth, incident, now=NOW)
    other = replace(turn, message_id="second", text="SECOND_PRIVATE_MARKER")
    journal.admit(other)
    repeated = _observe(root, other.text)
    assert repeated.fingerprint == observation.fingerprint
    assert repair.observe(other, repeated) == dict(first, created=False, admitted=False)
    assert current_repair_binding(f.auth, incident, now=NOW) == binding
    events = repair.timeline.events(incident)
    assert [event.event_type for event in events] == [
        "SELF_REPAIR_OBSERVED", "SELF_REPAIR_INITIATIVE_ADMITTED", "SELF_REPAIR_EVIDENCE_ADDED",
    ]
    target, content = local_repair_target(binding, root)
    assert content == {PATH: BASELINE}
    for marker in (turn.text, other.text, str(root)):
        assert marker not in repr((events, target, content))
    return target, root, repair, journal, turn


def test_repetition_is_bound_to_exact_source_and_new_bytes_need_a_new_incident(observed_target):
    target, root, repair, journal, turn = observed_target
    (root / PATH).write_bytes((BASELINE + "# new revision\n").encode())
    with pytest.raises(ValueError, match="observed repair source changed"):
        local_repair_target(target["failure"], root)
    third = replace(turn, message_id="third")
    journal.admit(third)
    new = repair.observe(third, _observe(root, third.text))
    assert new and new["created"] and new["incident_id"] != target["failure"]["incident_id"]


@pytest.mark.parametrize("protected", [
    "development/tests/operations/test_runtime_repair_evaluation.py",
    "adapters/postgres/owner_initiatives.py", "operations/runtime_repair_evaluation.py",
])
def test_even_a_misconfigured_target_cannot_offer_tests_or_authority(observed_target, tmp_path, protected):
    original, *_ = observed_target
    _, target, candidate = comparison_for(tmp_path, observed_target=original)
    value = candidate(BASELINE + "\n")
    target["sources"][protected] = target["sources"][PATH]
    value["files"][0]["path"] = protected
    with pytest.raises(ValueError, match="protected component"):
        validate_repair_candidate(target, value)


@pytest.mark.skipif(not os.environ.get("EVA_RUNTIME_REPAIR_TEST_IMAGE"), reason="explicit local Docker image required")
def test_replay_observed_failure_in_isolation_before_review(observed_target, tmp_path):
    original, *_ = observed_target
    evaluator, target, candidate = comparison_for(tmp_path, observed_target=original)
    worker = os.environ.get("EVA_RUNTIME_REPAIR_TEST_WORKER_IMAGE")
    if worker:
        target["installation"]["delegated-work-worker"]["image"] = worker
    proposed = candidate("def product_behavior(value):\n    return '' if value is None else value.strip()\n")
    report = evaluator.evaluate(target["target_id"], proposed)
    assert report["state"] == "awaiting_independent_review"
    assert report["installed"] is False
    assert report["semantic_improvement_verified"] is False
    assert report["expected_outcomes_outside_candidate"] is True
    assert set(report["services"]) == {"core", "delegated-work-worker"}
    for legs in report["services"].values():
        assert legs["baseline"]["cases"][0]["original_error_reproduced"] is True
        for leg in ("baseline", "candidate"):
            assert legs[leg]["changed_sources_executed"] is True
            assert len(legs[leg]["cases"]) == 3
            assert all(row["passed"] for row in legs[leg]["cases"])
