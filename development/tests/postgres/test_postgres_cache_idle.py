"""Run the maintenance guard against a real, isolated PostgreSQL schema."""
from datetime import UTC, datetime, timedelta

from eva.adapters.postgres.operational_timeline import external_timeline_scope, insert_initial_timeline_thread
from tests.postgres.test_scheduled_failure_return import database as database
from tools.reclaim_postgres_cache import _IDLE_QUERY


def test_storage_lifetime_is_not_execution_but_a_pending_proof_blocks(database):
    now = datetime.now(UTC).replace(microsecond=0)
    old = now - timedelta(minutes=5)
    scope = external_timeline_scope("tenant", "fixture", "missing")
    with database.connect() as conn:  # Roll back fixture events on close.
        conn.begin()
        insert_initial_timeline_thread(conn, scope, thread_id="memory:one", checkpoint_id="memory:reserved", occurred_at=old, data={},
            phase="memory_storage_reserved", deadline=now+timedelta(days=365))
        assert conn.exec_driver_sql(_IDLE_QUERY).scalar_one()
        insert_initial_timeline_thread(conn, scope, thread_id="delivery:one", checkpoint_id="delivery:claimed", occurred_at=old, data={},
            phase="delivery_claimed", status="waiting_for_proof", deadline=now+timedelta(minutes=1))
        assert not conn.exec_driver_sql(_IDLE_QUERY).scalar_one()


def test_future_schedule_allows_maintenance_only_outside_dispatch_window(database):
    now = datetime.now(UTC).replace(microsecond=0)
    old = now - timedelta(minutes=5)
    scope = external_timeline_scope("tenant", "fixture", "missing")
    with database.connect() as conn:  # Roll back fixture events on close.
        conn.begin()
        insert_initial_timeline_thread(conn, scope, thread_id="schedule:later", checkpoint_id="schedule:later:scheduled",
            occurred_at=old, data={}, phase="scheduled", status="active", deadline=now+timedelta(days=1))
        assert conn.exec_driver_sql(_IDLE_QUERY).scalar_one()
        insert_initial_timeline_thread(conn, scope, thread_id="schedule:soon", checkpoint_id="schedule:soon:scheduled",
            occurred_at=old, data={}, phase="scheduled", status="active", deadline=now+timedelta(minutes=1))
        assert not conn.exec_driver_sql(_IDLE_QUERY).scalar_one()
