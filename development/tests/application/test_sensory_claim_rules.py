"""Synthetic sensory checkpoints and verified timeline boundaries, without PostgreSQL."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Record
from unittest.mock import Mock, call

import pytest

from eva.adapters.postgres.operational_timeline import CheckpointConflict
from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
from eva.application.sensory import SensoryEvent
from eva.application.task_runtime import engine

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
THREAD = "sensory:household-initiative:fixture"


@pytest.mark.parametrize("lane,phase", [
    ("decision", "will_claimed"), ("expression", "expression_claimed"),
    ("revalidation", "will_revalidation_claimed"),
])
def test_lease_selection_preserves_order_expiry_and_attempts(lane, phase):
    waiting = Record(status="completed")
    exhausted = Record(status="failed", retry_count=3)
    missing = Record(phase=phase, status="active", deadline=None)
    live = Record(phase=phase, status="active", deadline=NOW + timedelta(microseconds=1))
    elapsed = Record(phase=phase, status="active", deadline=NOW)
    states = (waiting, missing, exhausted, live, elapsed)
    expected = ([(waiting, False), (exhausted, False), (elapsed, True)]
                if lane == "revalidation" else [(elapsed, True), (waiting, False)])
    assert engine().sensor_claim_candidates(states, lane, NOW) == expected


@pytest.mark.parametrize("marker", [False, 0, None, "false", True])
def test_only_literal_false_before_model_start_permits_recovery(marker):
    state = Record(phase="will_claimed")
    history = [Record(payload={"data": {"model_dispatch_started": marker}})]
    native = engine()
    assert native.sensor_dispatch_uncertain(state, history) is (marker is not False)
    assert native.sensor_dispatch_uncertain(state, [Record(payload={"data": {}})])
    assert native.sensor_dispatch_uncertain(state, [])
    state.phase = "will_model_started"
    assert native.sensor_dispatch_uncertain(state, history)


def household():
    store = PostgresSensoryEventStore.__new__(PostgresSensoryEventStore)
    store._decision_prefix = "sensory:household-initiative:"
    store._decision_lease_seconds = 60
    store._context_reviews_only = True
    store._initiative_authorizer = Mock()
    binding = {"audience": "fixture"}
    store._household_binding = Record(to_payload=lambda: binding, matches_event=lambda e: e.source == "household-initiative")
    state = Record(thread_id=THREAD, status="completed", phase="expression_pending",
                   revision=2, retry_count=1, operation_id="operation", last_error_fingerprint="a" * 64)
    claimed = Record(thread_id=THREAD, phase="expression_claimed", status="active",
                     deadline=NOW + timedelta(seconds=60), revision=3, retry_count=1, operation_id="operation")
    observed = Record(event_type="SENSORY_EVENT_OBSERVED", occurred_at=NOW,
                      payload={"data": {"source": "household-initiative",
                      "source_event_id": "household-initiative:fixture",
                      "event_type": "household_observation_review", "payload": {}}})
    prepared = Record(event_type="PROACTIVE_EXPRESSION_PREPARED", payload={"data": {
        "source_event_id": "household-initiative:fixture", "household_binding": dict(binding),
        "expression": "Fixture", "urgency": 1, "expression_expires_at_epoch": NOW.timestamp() + 30}})
    history = (observed, prepared)
    timeline = store._timeline = Mock()
    timeline.list_checkpoints.return_value = (Record(status="completed", thread_id="untouched"), state)
    timeline.events.return_value = history
    timeline.transition.return_value = claimed
    timeline.load_with_events.return_value = claimed, history
    return store, binding, timeline, history


def test_claim_reads_one_history_then_checks_live_authority_and_a_fresh_snapshot():
    store, binding, timeline, history = household()
    claim = store.claim_next_expression(now=NOW)
    assert claim is not None
    assert claim.text == "Fixture" and claim.revision == 3
    assert timeline.events.call_args_list == [call(THREAD)]
    timeline.load_with_events.assert_not_called()
    transition = timeline.transition.call_args.kwargs
    assert transition["checkpoint_id"] == THREAD + ":expression-claimed:3"
    assert transition["last_error_fingerprint"] == "a" * 64
    assert transition["retry_count"] == 1
    assert transition["data"] == {"source_event_id": claim.source_event_id, "urgency": 1}
    store.authorize_household_expression(claim, binding=binding, now=NOW)
    timeline.load_with_events.assert_called_once_with(THREAD)
    assert isinstance(store._initiative_authorizer, Mock)
    assert timeline.events.call_count == 1 and store._initiative_authorizer.call_count == 2
    with pytest.raises(CheckpointConflict):
        store.authorize_household_expression(claim, binding=binding, now=NOW + timedelta(seconds=30))
    history[-1].payload["data"]["household_binding"] = {"audience": "other"}
    with pytest.raises(ValueError, match="preparation audience"):
        store.authorize_household_expression(claim, binding=binding, now=NOW)
    timeline.transition.assert_called_once()


def test_expired_delivery_is_ambiguous_without_reopening_history():
    store, _, timeline, _ = household()
    claimed = timeline.transition.return_value
    timeline.list_checkpoints.return_value = (claimed,)
    assert store.claim_next_expression(now=claimed.deadline) is None
    timeline.events.assert_not_called()
    timeline.load_with_events.assert_not_called()
    transition = timeline.transition.call_args.kwargs
    assert transition["phase"] == "expression_ambiguous" and transition["status"] == "needs_help"
    assert transition["retry_count"] == 3 and transition["expected_revision"] == claimed.revision


def test_receipts_do_not_require_renewed_contact_authority_or_mix_audiences():
    store, binding, timeline, _ = household()
    claim = store.claim_next_expression(now=NOW)
    assert claim is not None
    assert isinstance(store._initiative_authorizer, Mock)
    store._initiative_authorizer.side_effect = AssertionError("receipt tried to renew permission")
    timeline.transition.reset_mock()
    later = NOW + timedelta(hours=1)
    with pytest.raises(ValueError, match="channel"):
        store.acknowledge_expression(claim, channel="telegram", provider_message_id="ok", now=later)
    with pytest.raises(ValueError, match="receipt is invalid"):
        store.acknowledge_household_expression(claim, binding=binding, disposition="offered",
                                                provider_message_id=None, now=later)
    timeline.transition.assert_not_called()
    store.acknowledge_household_expression(claim, binding=binding, disposition="interrupted",
                                           provider_message_id=None, now=later)
    receipt = timeline.transition.call_args.kwargs
    assert receipt["event_type"] == "PROACTIVE_EXPRESSION_INTERRUPTED"
    assert receipt["data"] == {"channel": "home_assistant", "provider_message_id": None,
        "source_event_id": claim.source_event_id, "disposition": "interrupted", "household_binding": binding}


def test_private_claim_rechecks_both_preparation_and_mandate_after_live_guard():
    from copy import deepcopy

    store, _, timeline, history = household()
    store._decision_prefix = "sensory:initiative-review:"
    store._household_binding = None
    store._initiative_principal_id = "owner"
    store._private_contact_authority = Mock(return_value=({}, "b" * 64))
    store._contact_revision = Mock(return_value=4)
    state = timeline.list_checkpoints.return_value[-1]
    timeline.list_checkpoints.return_value = (state,)
    state.thread_id = timeline.transition.return_value.thread_id = store._decision_prefix + "fixture"
    history[0].payload["data"].update(source="initiative-review",
        event_type="private_opportunity_review", source_event_id="initiative-review:fixture",
        private_contact_revision=4)
    source = SensoryEvent("initiative-review", "initiative-review:fixture", "private_opportunity_review", NOW, {})
    history[1].payload["data"] = {
        "source_event_id": "initiative-review:fixture", "expression": "Fixture", "urgency": 1,
        "private_contact": {"owner_principal_id": "owner", "mandate_sha256": "b" * 64,
            "source_sha256": store._private_expression_source_sha256(source)},
    }
    claim = store.claim_next_expression(now=NOW)
    assert claim is not None
    timeline.events.assert_called_once_with(state.thread_id)
    assert claim.thread_id == state.thread_id
    store.authorize_private_expression(claim, now=NOW)
    timeline.load_with_events.assert_called_once_with(claim.thread_id)
    replaced = deepcopy(history)
    replaced[1].payload["data"]["expression"] = "Different"
    timeline.load_with_events.return_value = timeline.transition.return_value, replaced
    with pytest.raises(CheckpointConflict):
        store.authorize_private_expression(claim, now=NOW)
    timeline.load_with_events.return_value = timeline.transition.return_value, history
    store._contact_revision.side_effect = [4, 5]
    with pytest.raises(ValueError, match="fresh review"):
        store.authorize_private_expression(claim, now=NOW)
    timeline.transition.assert_called_once()


def test_ambiguous_result_records_same_fingerprint_without_transport_details():
    store, _, timeline, _ = household()
    claim = store.claim_next_expression(now=NOW)
    assert claim is not None
    store.fail_expression(claim, TimeoutError("sensitive transport details"), now=NOW)
    failure = timeline.transition.call_args.kwargs
    assert failure["data"] == {"reason": "proactive expression acceptance is ambiguous",
                               "source_event_id": claim.source_event_id}
    timeline.list_checkpoints.return_value = (timeline.transition.return_value,)
    assert store.claim_next_expression(now=NOW + timedelta(seconds=60)) is None
    expired = timeline.transition.call_args.kwargs
    assert expired["last_error_fingerprint"] == failure["last_error_fingerprint"]
    assert expired["data"] == {"reason": "transport acceptance cannot be proven after claim expiry"}


def test_regular_claim_uses_latest_revalidated_event_and_reconstructs_receipt_once():
    store, _, timeline, (observed, prepared) = household()
    store._household_binding = None
    store._context_reviews_only = False
    store._recovery_started_at = None
    store._observation_freshness = timedelta(seconds=30)
    observed.occurred_at = NOW - timedelta(hours=1)
    observed.payload["data"].update(source="home-assistant", event_type="state_changed")
    fresh = Record(event_type="SENSORY_EVENT_REVALIDATED", occurred_at=NOW,
                   payload={"data": {**observed.payload["data"], "event_type": "observation_revalidated"}})
    history = (observed, fresh, prepared)
    timeline.events.return_value = history
    timeline.load_with_events.return_value = timeline.transition.return_value, history
    claim = store.claim_next_expression(now=NOW)
    assert claim is not None
    timeline.events.assert_called_once_with(THREAD)
    assert claim.text == "Fixture"
    store.acknowledge_expression_receipt(thread_id=THREAD, revision=claim.revision,
        channel="telegram", provider_message_id="fixture", now=NOW)
    timeline.load_with_events.assert_called_once_with(THREAD)
    timeline.load.assert_not_called()
    assert timeline.events.call_count == 1
    receipt = timeline.transition.call_args.kwargs
    assert receipt["event_type"] == "PROACTIVE_EXPRESSION_DELIVERED"
    assert receipt["data"] == {"source_event_id": claim.source_event_id,
                               "provider_message_id": "fixture", "channel": "telegram"}
