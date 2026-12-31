"""Resume identity, evidence freshness and private-delivery fences."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid5

import pytest

from eva.adapters.postgres.delegated_work import DelegatedWorkNotFound
from eva.application.task_runtime import engine
from eva.operations.delegated_work_delivery import result_messages


def test_native_successor_identity_uses_installation_previous_id_and_generation():
    scope = SimpleNamespace(installation_id=UUID(int=17))
    service = SimpleNamespace(store=SimpleNamespace(scope=scope))
    spec = SimpleNamespace(work_id="work:one", generation=3)
    previous = SimpleNamespace(spec=spec)
    planned = engine().delegation_resume_plan(service, previous, "resume", False, False)
    assert planned == ("work:eva-resume:" + str(uuid5(scope.installation_id, "work:one:4")),
                       False, False, False)
    assert planned == engine().delegation_resume_plan(service, previous, "resume", False, False)


def test_confirmed_correction_is_not_proof_of_a_stopped_action_outcome():
    work = SimpleNamespace(state="stopped", call_id="original",
        usage=SimpleNamespace(measurement="measured", completed_model_responses=1))
    outcome = engine().delegation_resume_outcome(work, True, None, "inserted")
    assert outcome["prior_outcome_unknown"] is True
    proof = {"kind": "verified_reads_before_stop"}
    replay = engine().delegation_resume_outcome(work, False, proof, "already_present")
    assert replay["prior_outcome_unknown"] is False
    assert replay["recovery"] == proof and "geen extra poging" in replay["guidance"]


def test_retention_and_exact_private_binding_are_required_before_delivery():
    owner, binding = UUID(int=1), UUID(int=2)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    spec = SimpleNamespace(owner_principal_id=str(owner), principal_binding_id=str(binding),
                           audience="private")
    work = SimpleNamespace(spec=spec, retention_until=now + timedelta(seconds=1))
    engine().delegation_retained(work, owner, binding, now)
    with pytest.raises(DelegatedWorkNotFound):
        engine().delegation_retained(work, owner, UUID(int=3), now)
    with pytest.raises(ValueError, match="retention"):
        engine().delegation_retained(work, owner, binding, work.retention_until)


def test_boundary_does_not_split_a_surrogate_pair_or_drop_bytes():
    text = "a" * 2999 + "😀" + "b" * 2998 + "é"
    assert result_messages("work:one", text) == ("a" * 2999, "😀" + "b" * 2998, "é")
    with pytest.raises(ValueError, match="saved result"):
        result_messages("work:one", "é" * 32769)
