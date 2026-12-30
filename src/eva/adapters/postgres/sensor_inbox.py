"""Rolling HA input. Only observations chosen for a review enter the journal."""
from datetime import timedelta
import time

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from eva.adapters.postgres.operational_timeline import (
    CheckpointState, _checkpoint_payload, _require_identifier, insert_initial_timeline_thread, operational_events,
)
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256

inbox = sa.Table(
    "sensor_inbox", sa.MetaData(),
    sa.Column("tenant_id", pg.UUID, primary_key=True),
    sa.Column("installation_id", pg.UUID, primary_key=True),
    sa.Column("thread_id", sa.Text(collation="C"), primary_key=True),
    sa.Column("occurred_at", pg.TIMESTAMP(timezone=True, precision=0), nullable=False),
    sa.Column("payload", pg.JSONB, nullable=False),
    sa.Column("payload_sha256", pg.BYTEA, nullable=False),
    sa.Column("pending", sa.Boolean, nullable=False),
    sa.Index("ix_sensor_inbox_time", "tenant_id", "installation_id", "occurred_at"),
    schema="eva_core",
)
_i, _e = inbox.c, operational_events.c
# Same source envelope, SHA and ordering on both sides of promotion.
observations = sa.union_all(
    sa.select(_e.tenant_id, _e.installation_id, _e.thread_id, _e.occurred_at,
              _e.payload, _e.payload_sha256).where(
        _e.event_type == "SENSORY_EVENT_OBSERVED", _e.sequence == 1),
    sa.select(_i.tenant_id, _i.installation_id, _i.thread_id, _i.occurred_at,
              _i.payload, _i.payload_sha256),
).subquery()


def _scope(scope):
    return sa.and_(_i.tenant_id == scope.tenant_id, _i.installation_id == scope.installation_id)


def maintenance(store):
    """Reuse the cold path even when HA goes quiet or disconnects."""
    timeline = store._timeline
    scope = timeline._scope_value
    due = 0.0

    def compact():
        nonlocal due
        if time.monotonic() >= due:
            with timeline._engine.begin() as conn:
                timeline.apply_scope(conn)
                now = conn.scalar(sa.select(sa.func.now())).replace(microsecond=0)
                # Newest whole second per entity, including every tied source
                # timestamp. Keep replay keys inside the decision window too.
                entity = _i.payload["data"]["payload"]["entity_id"].astext
                rows = sa.select(_i.thread_id, _i.occurred_at,
                    sa.func.max(_i.occurred_at).over(partition_by=(_i.payload["data"]["source"].astext, entity)).label("newest")
                ).where(_scope(scope), _i.occurred_at <= now).subquery().c
                obsolete = sa.select(rows.thread_id).where(sa.or_(
                    rows.occurred_at < now - timedelta(hours=24),
                    sa.and_(rows.occurred_at < rows.newest,
                            rows.occurred_at < now - store._observation_freshness)))
                conn.execute(inbox.delete().where(_scope(scope), _i.thread_id.in_(obsolete)))
            due = time.monotonic() + 300
        return "idle"

    return compact


def stage(timeline, event, data):
    from eva.application.free_will import _bounded_routine_decision
    scope = timeline._scope_value
    key = event.source_event_id
    thread = "sensory:" + key
    checkpoint = f"checkpoint:{key}:observed"
    _require_identifier(checkpoint, "checkpoint_id")
    state = CheckpointState(thread, checkpoint, key,
        "sensory_observed", "completed", 0, None, None, 1, event.occurred_at)
    with timeline._engine.begin() as conn:
        timeline.apply_scope(conn)
        # Skip the INSERT/DELETE pair for retries after promotion. Keep the
        # post-insert check too, since promotion can race this snapshot.
        recorded = sa.select(_e.payload_sha256).where(
            _e.tenant_id == scope.tenant_id, _e.installation_id == scope.installation_id,
            _e.thread_id == thread, _e.sequence == 1).scalar_subquery()
        clock, prior = conn.execute(sa.select(sa.func.now(), recorded)).one()
        now = clock.replace(microsecond=0)
        if event.occurred_at < now - timedelta(hours=24):
            return "expired"
        if event.occurred_at > now + timedelta(minutes=5):
            return "future"
        payload = _checkpoint_payload(state, data)
        digest = bytes.fromhex(canonical_sha256(payload))
        if prior is not None:
            if bytes(prior) != digest:
                raise RuntimeError("sensory event identity collision")
            return "already_retained"
        # Claim the inbox key before checking the journal. A concurrent promotion
        # deletes this key and appends the journal row in one transaction.
        inserted = conn.scalar(pg.insert(inbox).values(
            tenant_id=scope.tenant_id, installation_id=scope.installation_id,
            thread_id=thread, occurred_at=event.occurred_at, payload=payload,
            payload_sha256=digest, pending=_bounded_routine_decision(event) is None,
        ).on_conflict_do_nothing().returning(_i.thread_id))
        table = _e if inserted else observations.c
        query = sa.select(table.payload_sha256).where(
            table.tenant_id == scope.tenant_id, table.installation_id == scope.installation_id,
            table.thread_id == thread)
        existing = conn.scalar(query.where(_e.sequence == 1) if inserted else query)
        if existing is not None:
            if bytes(existing) != digest:
                raise RuntimeError("sensory event identity collision")
            if inserted:
                conn.execute(inbox.delete().where(_scope(scope), _i.thread_id == thread))
            return "already_retained"
        return "retained" if inserted else "already_retained"


def promote(conn, scope, thread, digest):
    """Transfer the exact input within the transaction that selects it."""
    row = conn.execute(inbox.delete().where(
        _scope(scope), _i.thread_id == thread).returning(
            _i.payload, _i.payload_sha256, _i.occurred_at)).first()
    if row is None:
        existing = conn.scalar(sa.select(_e.payload_sha256).where(
            _e.tenant_id == scope.tenant_id, _e.installation_id == scope.installation_id,
            _e.thread_id == thread, _e.sequence == 1, _e.event_type == "SENSORY_EVENT_OBSERVED"))
        if existing is None or bytes(existing).hex() != digest:
            raise ValueError("selected observation is no longer available")
        return
    key, data = engine().ha_inbox_source(row, thread, digest)
    insert_initial_timeline_thread(conn, scope, thread_id=thread,
        checkpoint_id=f"checkpoint:{key}:observed", operation_id=key, occurred_at=row.occurred_at,
        data=data, event_type="SENSORY_EVENT_OBSERVED", phase="sensory_observed", status="completed")


def promote_review(conn, scope, payload):
    """Only keep final references, after admission and context truncation."""
    # Native BTreeMap iteration locks the same source keys in a stable order.
    for key, digest in engine().sensor_review_sources(payload).items():
        promote(conn, scope, "sensory:" + key, digest)


def supersede(conn, scope, threads):
    if threads:
        conn.execute(inbox.update().where(
            _scope(scope), _i.pending, _i.thread_id.in_(threads)).values(pending=False))


def household_candidates(conn, scope, rows, now, freshness):
    # The Rust routine filter has already silenced ordinary motion and actuators.
    # Their latest state remains available to private context and attention.
    staged = conn.execute(sa.select(
        _i.thread_id, _i.payload.label("source_payload"), _i.payload_sha256.label("source_sha256"),
        _i.occurred_at.label("source_at"),
    ).where(_scope(scope), _i.pending, _i.occurred_at.between(now - freshness, now))
        .order_by(_i.occurred_at.desc(), _i.thread_id).limit(32)
        .with_for_update(skip_locked=True)).mappings().all()
    return sorted([*rows, *staged],
                  key=lambda r: (-r["source_at"].timestamp(), r["thread_id"]))[:32]
