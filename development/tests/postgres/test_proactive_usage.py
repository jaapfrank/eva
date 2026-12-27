"""Exercise the actual production query on a disposable PostgreSQL timeline."""
from dataclasses import replace
from datetime import datetime, timezone

from sqlalchemy import text

from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
from tests.postgres.test_household_observation_initiative import _shared, _signal
from tools.proactive_usage import USAGE_SQL


def test_motion_is_silenced_before_recall_and_meter_distinguishes_missing_usage(postgres_engine):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    tenant = "synthetic-meter"
    original = PostgresSensoryEventStore(postgres_engine, tenant_id=tenant, installation_id="home")
    shared = _shared(postgres_engine, tenant)
    with postgres_engine.connect() as conn:
        before = tuple(conn.exec_driver_sql(USAGE_SQL).one())
    for index in range(12):
        event = _signal(f"motion-{index}", at=now)
        payload = {**event.payload, "device_class": "motion"}
        if index % 2:
            payload.update(entity_id="event.synthetic_motion", old_state="2026-01-03T11:10:00Z",
                           new_state="2026-01-03T11:11:00Z")
        original.retain(replace(event, payload=payload))
    assert shared.next_household_observation(now=now) is None
    with postgres_engine.begin() as conn:
        assert tuple(conn.exec_driver_sql(USAGE_SQL).one()) == (before[0] + 12, *before[1:])
        # Use a temporary relation for deliberately malformed historical payloads.
        conn.execute(text("CREATE TEMP TABLE samples (event_type text, occurred_at timestamptz, payload jsonb) ON COMMIT DROP"))
        query = USAGE_SQL.replace("eva_core.operational_events", "samples")
        conn.exec_driver_sql("""
            INSERT INTO samples VALUES
            ('WILL_DECIDED', now(), '{"data":{"disposition":"silence","provider":"external","usage":null}}'),
            ('WILL_DECIDED', now(), '{"data":{"disposition":"silence","provider":"eva:unknown"}}'),
            ('WILL_DECISION_REJECTED', now(), '{"data":{"usage":{"measurement":"measured","input_tokens":30001}}}'),
            ('PROACTIVE_EXPRESSION_PREPARED', now(), '{"data":{"usage":{"measurement":"partial","input_tokens":12}}}'),
            ('WILL_DECIDED', now(), '{"data":{"usage":{"measurement":"measured","input_tokens":-1}}}'),
            ('WILL_DECIDED', now(), '{"data":{"usage":{"measurement":"measured","input_tokens":"bad"}}}'),
            ('WILL_USAGE_UNCERTAIN', now(), '{"data":{"usage":null}}'),
            ('WILL_USAGE_UNCERTAIN', now() - interval '2 hours', '{}'),
            ('SENSORY_EVENT_OBSERVED', now(), '{}')
        """)
        assert tuple(conn.exec_driver_sql(query).one()) == (7, 30013, 6)
