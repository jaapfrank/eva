"""Run the maintenance guard against a real, isolated PostgreSQL schema."""
from datetime import UTC, datetime, timedelta

from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, external_timeline_scope
from tests.postgres.test_scheduled_failure_return import database as database
from tools.reclaim_postgres_cache import _IDLE_QUERY


def test_storage_lifetime_is_not_execution_but_a_pending_proof_blocks(database):
    def idle():
        with database.begin() as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            return conn.exec_driver_sql(_IDLE_QUERY).scalar_one()

    assert idle()
    now = datetime.now(UTC).replace(microsecond=0)
    old = now - timedelta(minutes=5)
    store = PostgresOperationalTimeline(database, external_timeline_scope("tenant", "fixture", "missing"))
    store.create_thread(thread_id="memory:one", checkpoint_id="memory:reserved", occurred_at=old, data={},
        phase="memory_storage_reserved", deadline=now+timedelta(days=365))
    assert idle()
    store.create_thread(thread_id="delivery:one", checkpoint_id="delivery:claimed", occurred_at=old, data={},
        phase="delivery_claimed", status="waiting_for_proof", deadline=now+timedelta(minutes=1))
    assert not idle()
