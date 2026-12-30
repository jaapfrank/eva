"""Bounded retained context for one private initiative review, never live proof.

The caller owns current owner authorization and the already-scoped connection.
No connector is contacted, task resumed, or observation promoted to current truth.
"""
from datetime import UTC, datetime, timedelta
import hashlib
from itertools import groupby

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import (
    TimelineScope, operational_checkpoints, operational_events,
)
from eva.application.task_runtime import engine

_OBSERVATIONS = 8
_COMMITMENTS = 4
_MAX_BYTES = 8192


def _ordinary_work_snapshot(value, now):
    """Keep only the host's bounded current private work metadata, never authority."""
    return engine().review_snapshot(value, now)


def _own_orientation_history(connection, scope, principal_id, now):
    """Only completed private model decisions; contact has its own continuity port."""
    prefix = "sensory:initiative-review:" + hashlib.sha256(principal_id.encode()).hexdigest()[:24] + ":"
    e, c = operational_events, operational_checkpoints
    original, decision = e.alias("orientation_original"), e.alias("orientation_decision")
    newest_sequence = sa.select(sa.func.max(e.c.sequence)).where(
        e.c.tenant_id == c.c.tenant_id, e.c.installation_id == c.c.installation_id,
        e.c.thread_id == c.c.thread_id).correlate(c).scalar_subquery()
    rows = connection.execute(sa.select(c,
        original.c.payload.label("original"), original.c.payload_sha256.label("original_sha"),
        original.c.occurred_at.label("source_at"),
        decision.c.payload.label("decision"), decision.c.payload_sha256.label("decision_sha"),
        decision.c.occurred_at.label("decided_at"), newest_sequence.label("newest_sequence"),
    ).select_from(c.join(original, sa.and_(
        original.c.tenant_id == c.c.tenant_id, original.c.installation_id == c.c.installation_id,
        original.c.thread_id == c.c.thread_id, original.c.sequence == 1,
        original.c.event_type == "SENSORY_EVENT_OBSERVED",
    )).join(decision, sa.and_(
        decision.c.tenant_id == c.c.tenant_id, decision.c.installation_id == c.c.installation_id,
        decision.c.thread_id == c.c.thread_id, decision.c.sequence == c.c.revision,
        decision.c.event_type == "WILL_DECIDED",
    ))).where(
        c.c.tenant_id == scope.tenant_id, c.c.installation_id == scope.installation_id,
        c.c.thread_id.startswith(prefix), c.c.phase == "will_decided", c.c.status == "completed",
        c.c.updated_at <= now, decision.c.occurred_at >= now - timedelta(hours=48),
        decision.c.occurred_at <= now, original.c.occurred_at <= decision.c.occurred_at,
        decision.c.payload["data"]["usage"]["measurement"].astext == "measured",
        decision.c.payload["data"]["usage"]["model_attempts"].astext.op("~")("^[1-9][0-9]*$"),
    ).order_by(decision.c.occurred_at.desc(), c.c.thread_id).limit(4)).mappings().all()
    return engine().review_history(rows, prefix)


def read_private_initiative_context(connection, scope: TimelineScope,
                                   principal_id: str, now: datetime, *, ordinary_work=None,
                                   maintenance_observations=()) -> dict:
    """Snapshot admitted household history and exact-owner durable commitments.

    Ordinary delegated work has a separate current owner/source binding. A host
    reader may supply its bounded metadata; otherwise coverage stays unknown.
    Retained status is context, never permission to resume or repeat that work.
    """
    if not isinstance(principal_id, str) or not 0 < len(principal_id) <= 240:
        raise ValueError("initiative context requires its current private owner")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("initiative context clock must be timezone-aware")
    now = now.astimezone(UTC)
    from eva.adapters.postgres.sensor_inbox import observations as e
    c = operational_checkpoints
    source = e.c.payload["data"]["source"].astext
    entity = e.c.payload["data"]["payload"]["entity_id"].astext
    from eva.adapters.postgres.initiative_attention import SAME_SECOND_LIMIT, latest_push
    # Group before reading payloads. Keep at most one second per entity and
    # inspect its original source times, just like the selected attention.
    filters = (
        e.c.tenant_id == scope.tenant_id, e.c.installation_id == scope.installation_id,
        source.in_(("home_assistant", "home-assistant")),
        e.c.payload["data"]["event_type"].astext == "state_changed",
        e.c.occurred_at >= now - timedelta(hours=24), e.c.occurred_at <= now,
        entity.is_not(None),
    )
    newest = sa.func.max(e.c.occurred_at)
    heads = sa.select(source.label("origin"), entity.label("device"), newest.label("stamp")).where(
        *filters).group_by(source, entity).order_by(newest.desc(), source, entity).limit(_OBSERVATIONS + 1).subquery()
    tied = sa.select(e.c.payload, e.c.payload_sha256, e.c.occurred_at).where(
        *filters, source == heads.c.origin, entity == heads.c.device, e.c.occurred_at == heads.c.stamp,
    ).correlate(heads).limit(SAME_SECOND_LIMIT + 1).lateral()
    candidates = connection.execute(sa.select(heads, tied).select_from(heads.join(tied, sa.true())).order_by(
        heads.c.stamp.desc(), heads.c.origin, heads.c.device))
    rows = []
    uncertain = False
    for _, group in groupby(candidates, lambda row: (row.origin, row.device)):
        current = latest_push(list(group))
        if current is None:
            uncertain = True
        else:
            rows.append(current._mapping)
    # Only the current host-bound reader may provide this non-HA source. Keep
    # one bounded typed source ahead of household history; do not invent an entity.
    native = engine()
    observations = native.review_observations(rows, maintenance_observations, _OBSERVATIONS, native.sensor_projection)

    original, latest = operational_events.alias("commitment_original"), operational_events.alias("commitment_latest")
    goals = connection.execute(sa.select(
        original.c.payload.label("original"), original.c.payload_sha256.label("original_sha"),
        latest.c.payload.label("latest"), latest.c.payload_sha256.label("latest_sha"),
        c.c.thread_id, c.c.phase, c.c.status, c.c.revision, c.c.updated_at,
    ).select_from(original.join(c, sa.and_(
        c.c.tenant_id == original.c.tenant_id, c.c.installation_id == original.c.installation_id,
        c.c.thread_id == original.c.thread_id,
    )).join(latest, sa.and_(
        latest.c.tenant_id == c.c.tenant_id, latest.c.installation_id == c.c.installation_id,
        latest.c.thread_id == c.c.thread_id, latest.c.sequence == c.c.revision,
    ))).where(
        original.c.tenant_id == scope.tenant_id, original.c.installation_id == scope.installation_id,
        original.c.event_type == "GOAL_ADMITTED",
        original.c.payload["data"]["owner_id"].astext == principal_id,
        original.c.occurred_at <= now, c.c.updated_at <= now,
        # Completed historical tests are not today's obligations. Their immutable
        # history stays available; ordinary orientation needs live commitments
        # and recent transitions, not the latest few regardless of age.
        sa.or_(c.c.status != "completed",
               c.c.updated_at >= now - timedelta(hours=24)),
    ).order_by(
        # Recent closed history must not hide unresolved obligations. Within
        # those obligations, retain the earliest deadline before newer updates.
        # This is context selection only, including overdue needs-help states.
        sa.case((c.c.status != "completed", 0), else_=1),
        sa.case((c.c.status != "completed",
                 original.c.payload["data"]["wake"]["deadline"].astext.cast(
                     sa.DateTime(timezone=True))), else_=None).asc().nulls_last(),
        c.c.updated_at.desc(), c.c.thread_id,
    ).limit(_COMMITMENTS + 1)).mappings().all()
    history = _own_orientation_history(connection, scope, principal_id, now)
    truncated = uncertain or len(rows) + len(maintenance_observations) > _OBSERVATIONS
    return native.review_context(principal_id, now, observations, truncated,
                                 bool(maintenance_observations), goals, history, ordinary_work)
