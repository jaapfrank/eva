"""A resumed transport chain needs its own isolated set of goals."""
from datetime import timedelta

from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_work_outcome_audit import audit


def test_digital_transport_receipt_only_counts_once_for_the_resumed_goal(database):
    from tests.postgres.test_delegated_delivery_store import _digital_return_chain

    _, specs, _, delivery, _, _, _ = _digital_return_chain(database, "goal-receipt")

    def only_goal():
        goal, = (row for row in audit(database).values() if row.goals)
        assert goal.goals == goal.goals_saved == goal.saved_after_resume == 1
        assert goal.saved_offered == goal.goals_offered == 0
        assert goal.saved_dashboard == goal.saved_dashboard_unclaimed == 0
        return goal

    assert only_goal().saved_unclaimed == 1
    claim = delivery.claim_next(now=NOW + timedelta(seconds=80))
    assert claim is not None and claim.work_id == specs[-1].work_id
    assert only_goal().saved_unconfirmed == 1
    for offset in (81, 82):
        delivery.acknowledge(claim, "42:7", now=NOW + timedelta(seconds=offset))
        final = only_goal()
        assert final.saved_receipted == final.goals_receipted == final.goals_saved_ack == 1
        assert final.saved_unclaimed == final.saved_unconfirmed == 0
