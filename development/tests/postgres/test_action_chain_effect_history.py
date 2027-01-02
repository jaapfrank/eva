"""An effect replay must reuse exactly the authorized physical proof in its transaction."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from sqlalchemy.engine import result_tuple

from eva.adapters.postgres import action_chain_effect_result_validation as history
from tests.support.stored_action_chain_effect import (
    effect_completion_context,
    project_stored_action_chain_effect_proof,
)
from eva.adapters.postgres.action_chain_ledger import ActionChainCorrupt
from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.application.action_chain_effect_advances import ActionChainEffectProofError
from eva.contracts.connector_rpc import ConnectorInitializeRequest
from eva.contracts.execution import EffectAttempt, EffectIntent, ReadObservation
from eva.contracts.planning import ValidatedPlan
from tests.application.test_action_chain_effect_advances import NOW, _projection, _readback
from tests.application.test_action_chain_provider_results import _fixture


INTENT, STEP, ATTEMPT = (UUID(int=i) for i in (1, 2, 3))
SCOPE = TimelineScope.for_installation("tenant", "installation")


def _stored(connection):
    readback = _readback(effect_intent_id=str(INTENT), read_attempt_id=str(ATTEMPT))
    observation = ReadObservation.model_validate({
        "schema_version": 1,
        "contract": "ReadObservation/v1",
        "observation_id": "observation:1",
        "read_intent_id": readback.read_intent_id,
        "read_attempt_id": readback.read_attempt_id,
        "provider_resource_id": readback.provider_resource_id,
        "retrieved_at": readback.observed_at,
        "observed_at": readback.observed_at,
        "normalized_value": {
            "idempotencyKey": readback.idempotency_key,
            "matchStatus": readback.match_status,
            "payload": {"state": "on"},
            "requestSha256": readback.request_sha256,
        },
        "response_sha256": "2" * 64,
        "trust": "verified_external",
        "evidence_ref": readback.evidence_ref,
    })
    rows = Mock()
    rows.all.return_value = [SimpleNamespace(
        payload=readback.model_dump(mode="json"), read_attempt_id=ATTEMPT,
    )]
    observations = Mock()
    observations.one_or_none.return_value = SimpleNamespace(payload=observation.model_dump(mode="json"))
    connection.execute.side_effect = [rows, observations]
    return project_stored_action_chain_effect_proof(
        connection, SCOPE, effect_intent_id=INTENT, projection=_projection(),
        resource="switch.test", arguments={"state": "on"},
        provider_accepted_at=NOW - timedelta(seconds=6), verified_at=NOW,
        deadline=NOW + timedelta(minutes=1), corrupt=ActionChainCorrupt,
    )


@pytest.fixture
def replay(monkeypatch):
    connection = Mock()
    proof, readback, observation = _stored(connection)
    assert connection.execute.call_count == 2
    connection.execute.reset_mock(side_effect=True)
    data = effect_completion_context(
        effect_step_id=STEP, projection=_projection(), proof=proof, readback=readback,
        observation=observation, released_step_ids=(UUID(int=4),),
    )
    latest = SimpleNamespace(sequence=4, occurred_at=NOW, event_type="STATE_VERIFIED", payload={"data": data})
    checkpoint = SimpleNamespace(phase="action_chain_effect_state_verified", status="completed", updated_at=NOW)
    previous = SimpleNamespace(payload={
        "checkpoint": {"phase": "accepted", "status": "active", "updated_at": "2026-08-20T12:00:10Z"},
        "data": {},
    })
    terminal = Mock()
    physical = Mock(return_value=(readback, observation))
    monkeypatch.setattr(history, "chain_head", Mock(return_value=(latest, checkpoint)))
    monkeypatch.setattr(history, "_previous_event", Mock(return_value=previous))
    monkeypatch.setattr(history, "validate_action_chain_effect_terminal", terminal)
    monkeypatch.setattr(history, "validate_action_chain_effect_readback_preparation", physical)

    grants = ConnectorInitializeRequest.model_validate(_fixture("connector-initialize-request")).params
    intent = EffectIntent.model_validate({**_fixture("effect-intent"), "effect_intent_id": str(INTENT)})
    attempt = EffectAttempt.model_validate({**_fixture("effect-attempt"), "effect_intent_id": str(INTENT)})
    plan = ValidatedPlan.model_validate(_fixture("validated-plan"))
    intent_row = result_tuple(["effect_intent_id", "updated_at"])((INTENT, NOW))
    attempt_row = result_tuple(["updated_at"])((NOW - timedelta(seconds=6),))

    def reload(*, verified: bool = True) -> None:
        history.validate_action_chain_effect_history(
            connection, SCOPE, operation_id="effect", plan_id=UUID(int=5), plan_step_id=STEP,
            state=history.ReconstructedActionChainEffectState(intent, attempt, terminal=True, verified=verified),
            plan=plan,
            action_arguments={"state": "on"}, action_resource="switch.test", effect_verification=_projection(),
            capability_manifest=grants.capability_manifest, binding=grants.connector_binding,
            capability_grant=grants.capability_grant, credential_grant=grants.credential_grant,
            intent_row=intent_row, attempt_row=attempt_row,
            expected_authorization_data={}, retention_policy_id="retention", retention_until=NOW,
            corrupt=ActionChainCorrupt,
        )

    return SimpleNamespace(
        connection=connection, terminal=terminal, previous=previous, physical=physical,
        reload=reload, data=data, observation=observation,
    )


def test_reloading_checked_pair_issues_no_additional_proof_queries(replay):
    replay.reload()
    replay.terminal.assert_called_once()
    assert replay.terminal.call_args.kwargs["latest"] is replay.previous
    assert replay.terminal.call_args.kwargs["verified_at"] == NOW
    replay.physical.assert_called_once()
    replay.connection.execute.assert_not_called()


def test_interrupted_read_is_allowed_only_before_completion(replay):
    replay.physical.return_value = None
    replay.reload(verified=False)
    with pytest.raises(ActionChainCorrupt, match="readback cardinality"):
        replay.reload()
    replay.connection.execute.assert_not_called()


def test_replay_rechecks_the_stored_state_and_its_binding(replay):
    replay.observation.normalized_value["payload"]["state"] = "off"
    with pytest.raises(ActionChainCorrupt, match="proof is invalid") as failure:
        replay.reload()
    assert isinstance(failure.value.__cause__, ActionChainEffectProofError)
    replay.observation.normalized_value["payload"]["state"] = "on"
    readback, observation = replay.physical.return_value
    replay.physical.return_value = (readback, observation.model_copy(update={"evidence_ref": "another"}))
    with pytest.raises(ActionChainCorrupt, match="proof binding differs"):
        replay.reload()


def test_replay_rejects_malformed_releases_and_changed_projection_hash(replay):
    replay.data["released_step_ids"] = ["invalid"]
    with pytest.raises(ActionChainCorrupt, match="released steps are invalid"):
        replay.reload()
    replay.data["released_step_ids"] = [str(UUID(int=4))]
    replay.data["verification_projection_sha256"] = "0" * 64
    with pytest.raises(ActionChainCorrupt, match="timeline binding differs"):
        replay.reload()
