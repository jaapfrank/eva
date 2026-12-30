"""Atomic postponement of an explicitly selected, delivered one-shot reminder."""
from __future__ import annotations

from datetime import timedelta
import hashlib
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.postgres.household_triggers import PostgresHouseholdTriggerStore, TriggerScope, _triggers
from eva.adapters.postgres.proactive_feedback import FeedbackScope, PostgresProactiveFeedbackStore


_DELIVERY = "pf_"
_TIMER = "pft_"
_REQUESTED = "pft_s_"


def delivery_key(token, chat_id, *, timer=False, requested=False):
    """Opaque Telegram callback and receipt key for this exact fire and destination."""
    prefix = (_REQUESTED if requested else _TIMER) if timer else _DELIVERY
    return prefix + hashlib.sha256(f"{token}:{chat_id}".encode()).hexdigest()[:32]


def matches_delivery(trigger, notification_id, chat_id):
    """SQL prefilter for the same last-fire keys. The reader rechecks each receipt."""
    token = trigger.match_config["_fires"][-1]["token"].astext
    digest = sa.func.sha256(sa.func.convert_to(token + ":" + chat_id, "UTF8"))
    suffix = sa.func.left(sa.func.encode(digest, "hex"), 32)
    prefix = sa.func.left(notification_id, sa.func.length(notification_id) - 32)
    return sa.and_(sa.func.right(notification_id, 32) == suffix, sa.or_(
        prefix == _DELIVERY,
        sa.and_(trigger.trigger_kind == "one_shot", prefix.in_((_TIMER, _REQUESTED))),
    ))


def postpone_timer(engine, scope: FeedbackScope, principal, chat_id, notification_id, *, now, due):
    """Lock the receipt then the original timer. No cloned jobs, commands or model runs."""
    if (not notification_id.startswith("pft_") or not chat_id or not str(chat_id).isdigit()
            or due <= now or due - now > timedelta(hours=12)):
        return None
    feedback = PostgresProactiveFeedbackStore(engine, scope=scope)
    timers = PostgresHouseholdTriggerStore(engine, TriggerScope(scope.tenant_id, scope.installation_id))
    notes = feedback._table
    with engine.begin() as conn:
        feedback._apply_scope(conn)
        match = sa.and_(feedback._scope_where(), notes.c.principal_id == UUID(principal),
            notes.c.notification_id == notification_id, notes.c.channel == "telegram")
        note = conn.execute(sa.select(notes).where(match).with_for_update()).one_or_none()
        if (note is None or note.outcome != "pending" or note.created_at > now
                or note.expires_at is None or note.expires_at <= now):
            return None
        timers._apply(conn)
        t = _triggers.c
        candidates = conn.execute(sa.select(_triggers).where(timers._where, t.principal_id == UUID(principal),
            t.trigger_kind == "one_shot", t.execution_mode == "deterministic", t.status == "completed",
            t.name == note.title, t.last_fired_at <= note.created_at
        ).order_by(t.trigger_id).with_for_update()).all()
        for row in candidates:
            history = row.match_config.get("_fires", [])
            if (not history or history[-1].get("state") != "delivered"
                    or delivery_key(history[-1]["token"], chat_id, timer=True,
                                    requested=notification_id.startswith("pft_s_")) != notification_id):
                continue
            # Keep the existing audit history. Pausing and resuming this future
            # occurrence should not be mistaken for replay of a spent timer.
            cfg = {**row.match_config, "_postponed_after": history[-1]["token"]}
            conn.execute(_triggers.update().where(timers._where, t.trigger_id == row.trigger_id)
                         .values(status="active", fire_at=due, updated_at=now, match_config=cfg))
            conn.execute(notes.update().where(match).values(outcome="snoozed", acted_at=now))
            return due
    return None
