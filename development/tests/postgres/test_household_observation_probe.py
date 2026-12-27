"""Disposable scope check with synthetic aggregate events only."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy.engine import Engine
from tests.postgres.test_operational_timeline import timeline_engine as timeline_engine

from eva.adapters.postgres.household_observation_probe import PostgresHouseholdObservationProbe
from eva.adapters.postgres.operational_timeline import (
    PostgresOperationalTimeline, TimelineScope, external_timeline_scope,
)


def test_runtime_journal_is_distinct_from_dashboard_and_other_installations(timeline_engine: Engine):
    dashboard = TimelineScope(uuid4(), uuid4())
    journal = external_timeline_scope("test", "one", "missing scope")
    other = external_timeline_scope("test", "two", "missing scope")
    now = datetime.now(UTC).replace(microsecond=0)
    for scope, count in ((journal, 2), (dashboard, 1), (other, 3)):
        for i in range(count):
            for event in ("INGRESS_COMMITTED", "STATE_VERIFIED"):
                key = f"synthetic-{event}-{i}"
                PostgresOperationalTimeline(timeline_engine, scope).create_thread(
                    thread_id=key, checkpoint_id=key, event_type=event, occurred_at=now, data={})
    probe = PostgresHouseholdObservationProbe(
        timeline_engine, tenant_id=dashboard.tenant_id, installation_id=dashboard.installation_id,
        conversation_scope=journal,
    )
    result = probe()
    assert result["ingress_turns_7d"] == result["ingress_turns_24h"] == 2
    assert result["verified_tool_effects_7d"] == 2
    assert result["delegated_work_completed_7d"] == 0
    assert result == probe()


def test_activity_counts_only_seven_utc_dates_and_ignores_future_events(timeline_engine: Engine):
    scope = TimelineScope(uuid4(), uuid4())
    journal = PostgresOperationalTimeline(timeline_engine, scope)
    now = datetime.now(UTC).replace(microsecond=0)
    for days in range(7):
        key = f"synthetic-day-{days}"
        journal.create_thread(thread_id=key, checkpoint_id=key, event_type="INGRESS_COMMITTED",
                              occurred_at=now.replace(hour=0, minute=0, second=0) - timedelta(days=days), data={})
    journal.create_thread(thread_id="edge", checkpoint_id="edge", event_type="INGRESS_COMMITTED",
                          occurred_at=now.replace(hour=23, minute=59, second=59) - timedelta(days=7), data={})
    for event in ("INGRESS_COMMITTED", "STATE_VERIFIED"):
        journal.create_thread(thread_id=event, checkpoint_id=event, event_type=event,
                              occurred_at=now + timedelta(hours=1), data={})
    result = PostgresHouseholdObservationProbe(
        timeline_engine, tenant_id=scope.tenant_id, installation_id=scope.installation_id)()
    assert result["active_ingress_days_7d"] == 7
    assert result["ingress_turns_24h"] == 1
    assert result["verified_tool_effects_7d"] == 0
