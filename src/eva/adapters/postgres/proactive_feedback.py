"""PostgreSQL & in-memory store for `eva_core.proactive_feedback` (#102).

Persists proactive escalation deliveries, user button actions
(`executed | snoozed | dismissed | muted`), and implicit expirations
(`expired_ignored`) per verified `principal_id` with full RLS tenant/installation
isolation. Computes deterministic Implicit-Ignore Bandit backoff
(`24h -> 72h -> 14d`) and tier demotion in 0 LLM tokens.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Protocol, Sequence
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from eva.adapters.postgres.scope import set_local_scope

VALID_FEEDBACK_OUTCOMES = frozenset(
    {"pending", "executed", "snoozed", "dismissed", "muted", "expired_ignored"}
)
ACTION_TO_OUTCOME: dict[str, str] = {
    "execute": "executed",
    "snooze": "snoozed",
    "dismiss": "dismissed",
    "mute": "muted",
}
_IGNORE_OUTCOMES = frozenset({"expired_ignored", "dismissed", "snoozed"})
_BACKOFF_HOURS: tuple[int, ...] = (24, 72, 336)  # 24h -> 72h -> 14d
_SINGLE_SNOOZE_HOURS = 4


def proactive_feedback_table(metadata: sa.MetaData) -> sa.Table:
    """Register `eva_core.proactive_feedback` on *metadata* (RLS-enforced)."""
    existing = metadata.tables.get("eva_core.proactive_feedback")
    if existing is not None:
        return existing
    return sa.Table(
        "proactive_feedback",
        metadata,
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("installation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("feedback_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("principal_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("notification_id", sa.String(length=96), nullable=False),
        sa.Column("topic_key", sa.String(length=120), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("tier", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "tenant_id", "installation_id", "feedback_id", name="pk_eva_proactive_feedback"
        ),
        sa.UniqueConstraint(
            "tenant_id", "installation_id", "notification_id", name="uq_eva_proactive_feedback_notif"
        ),
        sa.Index(
            "ix_eva_proactive_feedback_lookup",
            "tenant_id", "installation_id", "principal_id", "topic_key", "created_at",
        ),
        schema="eva_core",
    )


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _clean_uuid(value: str, label: str) -> str:
    try:
        return str(UUID(str(value).strip()))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"invalid UUID for {label}") from exc


@dataclass(frozen=True, slots=True)
class FeedbackScope:
    tenant_id: str
    installation_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", _clean_uuid(self.tenant_id, "tenant_id"))
        object.__setattr__(self, "installation_id", _clean_uuid(self.installation_id, "installation_id"))


@dataclass(frozen=True, slots=True)
class ProactiveFeedbackRecord:
    tenant_id: str
    installation_id: str
    feedback_id: str
    principal_id: str
    notification_id: str
    topic_key: str
    channel: str
    tier: int
    title: str
    body: str
    outcome: str
    expires_at: datetime | None
    acted_at: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BanditTopicState:
    """Deterministic Implicit-Ignore Bandit state for `(principal_id, topic_key)`."""

    principal_id: str
    topic_key: str
    consecutive_ignores: int
    tier_penalty: int
    backoff_until: datetime | None
    muted: bool
    last_outcome: str | None
    last_event_at: datetime | None


def evaluate_bandit_records(
    records: Sequence[ProactiveFeedbackRecord],
    *,
    principal_id: str,
    topic_key: str,
    now: datetime,
) -> BanditTopicState:
    """Compute exponential backoff (`24h -> 72h -> 14d`) and tier penalty from history."""
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    ordered = sorted(records, key=lambda r: r.created_at, reverse=True)
    settled: list[ProactiveFeedbackRecord] = []
    for rec in ordered:
        if rec.tier == 4:
            continue  # Tier 4 safety overrides never reset mute or Bandit backoff
        if rec.outcome in {"snoozed", "dismissed"} and rec.notification_id.startswith("pft_"):
            # Closing or moving a requested timer isn't ignoring a suggestion.
            continue
        if rec.outcome == "pending":
            if rec.expires_at is not None and rec.expires_at <= now_utc:
                settled.append(replace(rec, outcome="expired_ignored", acted_at=rec.expires_at))
            continue
        settled.append(rec)
    if not settled:
        return BanditTopicState(principal_id, topic_key, 0, 0, None, False, None, None)

    latest = settled[0]
    latest_ts = latest.acted_at or latest.created_at
    if latest.outcome == "muted":
        return BanditTopicState(principal_id, topic_key, 0, 4, None, True, "muted", latest_ts)

    consecutive = 0
    for rec in settled:
        if rec.outcome == "executed":
            break
        if rec.outcome in _IGNORE_OUTCOMES:
            consecutive += 1
        elif rec.outcome == "muted":
            return BanditTopicState(principal_id, topic_key, consecutive, 4, None, True, "muted", latest_ts)

    if consecutive >= 2:
        idx = min(consecutive - 2, len(_BACKOFF_HOURS) - 1)
        return BanditTopicState(
            principal_id, topic_key, consecutive, min(consecutive - 1, 2),
            latest_ts + timedelta(hours=_BACKOFF_HOURS[idx]), False, latest.outcome, latest_ts,
        )
    if latest.outcome == "snoozed":
        return BanditTopicState(
            principal_id, topic_key, consecutive, 0,
            latest_ts + timedelta(hours=_SINGLE_SNOOZE_HOURS), False, "snoozed", latest_ts,
        )
    return BanditTopicState(principal_id, topic_key, consecutive, 0, None, False, latest.outcome, latest_ts)


class ProactiveFeedbackStore(Protocol):
    def record_delivery(
        self, *, principal_id: str, notification_id: str, topic_key: str, channel: str,
        tier: int, title: str, body: str, outcome: str = "pending",
        expires_at: datetime | None = None, now: datetime | None = None,
    ) -> ProactiveFeedbackRecord: ...
    def expire_stale(self, *, now: datetime) -> int: ...
    def record_action(
        self, notification_id: str, *, principal_id: str, action: str, now: datetime | None = None,
    ) -> ProactiveFeedbackRecord | None: ...
    def get_by_notification_id(self, notification_id: str) -> ProactiveFeedbackRecord | None: ...
    def evaluate_bandit(self, *, principal_id: str, topic_key: str, now: datetime) -> BanditTopicState: ...
    def count_delivered_today(self, *, principal_id: str, since_utc: datetime) -> int: ...
    def list_recent(self, *, principal_id: str | None = None, limit: int = 50) -> list[ProactiveFeedbackRecord]: ...


def _row_to_record(row: Any) -> ProactiveFeedbackRecord:
    return ProactiveFeedbackRecord(
        tenant_id=str(row.tenant_id), installation_id=str(row.installation_id),
        feedback_id=str(row.feedback_id), principal_id=str(row.principal_id),
        notification_id=str(row.notification_id), topic_key=str(row.topic_key),
        channel=str(row.channel), tier=int(row.tier), title=str(row.title),
        body=str(row.body), outcome=str(row.outcome), expires_at=_as_utc(row.expires_at),
        acted_at=_as_utc(row.acted_at), created_at=_as_utc(row.created_at) or datetime.now(timezone.utc),
    )


class PostgresProactiveFeedbackStore:
    """Synchronous SQLAlchemy 2.0 + RLS store for `eva_core.proactive_feedback`."""

    def __init__(self, engine: sa.Engine, *, scope: FeedbackScope) -> None:
        self._engine = engine
        self._scope = scope
        self._tenant_uuid = UUID(scope.tenant_id)
        self._install_uuid = UUID(scope.installation_id)
        self._table = proactive_feedback_table(sa.MetaData())

    def _apply_scope(self, conn: sa.Connection) -> None:
        conn.exec_driver_sql("SET LOCAL ROLE eva_runtime")
        set_local_scope(conn, tenant_id=self._scope.tenant_id, installation_id=self._scope.installation_id)

    def _scope_where(self) -> Any:
        t = self._table
        return sa.and_(t.c.tenant_id == self._tenant_uuid, t.c.installation_id == self._install_uuid)

    def record_delivery(
        self, *, principal_id: str, notification_id: str, topic_key: str, channel: str,
        tier: int, title: str, body: str, outcome: str = "pending",
        expires_at: datetime | None = None, now: datetime | None = None,
    ) -> ProactiveFeedbackRecord:
        if outcome not in VALID_FEEDBACK_OUTCOMES:
            raise ValueError(f"invalid feedback outcome: {outcome}")
        if not 0 <= tier <= 4:
            raise ValueError("escalation tier must be 0..4")
        clean_pid = _clean_uuid(principal_id, "principal_id")
        ts = _as_utc(now) or datetime.now(timezone.utc)
        t = self._table
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            row = conn.execute(
                sa.insert(t).values(
                    tenant_id=self._tenant_uuid, installation_id=self._install_uuid,
                    feedback_id=uuid4(), principal_id=UUID(clean_pid),
                    notification_id=notification_id.strip()[:96],
                    topic_key=topic_key.strip().lower()[:120],
                    channel=channel.strip()[:32], tier=int(tier),
                    title=title.strip()[:160], body=body[:2000], outcome=outcome,
                    expires_at=_as_utc(expires_at), acted_at=None if outcome == "pending" else ts,
                    created_at=ts,
                ).returning(t)
            ).one()
            return _row_to_record(row)

    def expire_stale(self, *, now: datetime) -> int:
        ts = _as_utc(now) or datetime.now(timezone.utc)
        t = self._table
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            res = conn.execute(
                sa.update(t).where(
                    self._scope_where(), t.c.outcome == "pending",
                    t.c.expires_at.is_not(None), t.c.expires_at <= ts,
                ).values(outcome="expired_ignored", acted_at=t.c.expires_at)
            )
            return int(res.rowcount or 0)

    def record_action(
        self, notification_id: str, *, principal_id: str, action: str, now: datetime | None = None,
    ) -> ProactiveFeedbackRecord | None:
        if notification_id.startswith("pft_") and action != "dismiss":
            return None  # Timer snooze requires the private, atomic callback.
        outcome = ACTION_TO_OUTCOME.get(action.strip().lower())
        if outcome is None:
            raise ValueError(f"unsupported feedback action: {action}")
        clean_pid = _clean_uuid(principal_id, "principal_id")
        ts = _as_utc(now) or datetime.now(timezone.utc)
        t = self._table
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            row = conn.execute(
                sa.update(t).where(
                    self._scope_where(),
                    t.c.notification_id == notification_id.strip(),
                    t.c.principal_id == UUID(clean_pid),
                    t.c.outcome == "pending" if notification_id.startswith("pft_") else sa.true(),
                ).values(outcome=outcome, acted_at=ts).returning(t)
            ).one_or_none()
            return None if row is None else _row_to_record(row)

    def get_by_notification_id(self, notification_id: str) -> ProactiveFeedbackRecord | None:
        t = self._table
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            row = conn.execute(
                sa.select(t).where(self._scope_where(), t.c.notification_id == notification_id.strip())
            ).one_or_none()
            return None if row is None else _row_to_record(row)

    def evaluate_bandit(self, *, principal_id: str, topic_key: str, now: datetime) -> BanditTopicState:
        clean_pid = _clean_uuid(principal_id, "principal_id")
        clean_topic = topic_key.strip().lower()[:120]
        ts = _as_utc(now) or datetime.now(timezone.utc)
        t = self._table
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            conn.execute(
                sa.update(t).where(
                    self._scope_where(), t.c.principal_id == UUID(clean_pid),
                    t.c.topic_key == clean_topic, t.c.outcome == "pending",
                    t.c.expires_at.is_not(None), t.c.expires_at <= ts,
                ).values(outcome="expired_ignored", acted_at=t.c.expires_at)
            )
            rows = conn.execute(
                sa.select(t).where(
                    self._scope_where(), t.c.principal_id == UUID(clean_pid), t.c.topic_key == clean_topic,
                ).order_by(t.c.created_at.desc()).limit(20)
            ).all()
        return evaluate_bandit_records([_row_to_record(r) for r in rows], principal_id=clean_pid, topic_key=clean_topic, now=ts)

    def count_delivered_today(self, *, principal_id: str, since_utc: datetime) -> int:
        clean_pid = _clean_uuid(principal_id, "principal_id")
        since = _as_utc(since_utc) or datetime.now(timezone.utc)
        t = self._table
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            count = conn.execute(
                sa.select(sa.func.count()).select_from(t).where(
                    self._scope_where(), t.c.principal_id == UUID(clean_pid),
                    t.c.tier >= 1, t.c.created_at >= since,
                    ~t.c.notification_id.startswith("pft_s_", autoescape=True),
                )
            ).scalar_one()
            return int(count or 0)

    def list_recent(self, *, principal_id: str | None = None, limit: int = 50) -> list[ProactiveFeedbackRecord]:
        t = self._table
        stmt = sa.select(t).where(self._scope_where())
        if principal_id is not None:
            stmt = stmt.where(t.c.principal_id == UUID(_clean_uuid(principal_id, "principal_id")))
        stmt = stmt.order_by(t.c.created_at.desc()).limit(max(1, min(int(limit), 200)))
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            return [_row_to_record(r) for r in conn.execute(stmt).all()]

    def delete_by_notification_id(self, notification_id: str) -> bool:
        t = self._table
        with self._engine.begin() as conn:
            self._apply_scope(conn)
            res = conn.execute(
                sa.delete(t).where(self._scope_where(), t.c.notification_id == notification_id.strip())
            )
            return int(res.rowcount or 0) > 0


class InMemoryProactiveFeedbackStore:
    """Thread-safe in-memory mirror of `PostgresProactiveFeedbackStore` for tests."""

    def __init__(self, *, tenant_id: str | None = None, installation_id: str | None = None) -> None:
        self._tenant_id = tenant_id or str(uuid4())
        self._installation_id = installation_id or str(uuid4())
        self._lock = RLock()
        self._rows: dict[str, ProactiveFeedbackRecord] = {}

    def record_delivery(
        self, *, principal_id: str, notification_id: str, topic_key: str, channel: str,
        tier: int, title: str, body: str, outcome: str = "pending",
        expires_at: datetime | None = None, now: datetime | None = None,
    ) -> ProactiveFeedbackRecord:
        if outcome not in VALID_FEEDBACK_OUTCOMES:
            raise ValueError(f"invalid feedback outcome: {outcome}")
        if not 0 <= tier <= 4:
            raise ValueError("escalation tier must be 0..4")
        clean_pid = _clean_uuid(principal_id, "principal_id")
        ts = _as_utc(now) or datetime.now(timezone.utc)
        rec = ProactiveFeedbackRecord(
            self._tenant_id, self._installation_id, str(uuid4()), clean_pid,
            notification_id.strip()[:96], topic_key.strip().lower()[:120],
            channel.strip()[:32], int(tier), title.strip()[:160], body[:2000],
            outcome, _as_utc(expires_at), None if outcome == "pending" else ts, ts,
        )
        with self._lock:
            self._rows[rec.notification_id] = rec
        return rec

    def expire_stale(self, *, now: datetime) -> int:
        ts = _as_utc(now) or datetime.now(timezone.utc)
        expired = 0
        with self._lock:
            for nid, rec in list(self._rows.items()):
                if rec.outcome == "pending" and rec.expires_at is not None and rec.expires_at <= ts:
                    self._rows[nid] = replace(rec, outcome="expired_ignored", acted_at=rec.expires_at)
                    expired += 1
        return expired

    def record_action(
        self, notification_id: str, *, principal_id: str, action: str, now: datetime | None = None,
    ) -> ProactiveFeedbackRecord | None:
        if notification_id.startswith("pft_") and action != "dismiss":
            return None  # Timer snooze requires the private, atomic callback.
        outcome = ACTION_TO_OUTCOME.get(action.strip().lower())
        if outcome is None:
            raise ValueError(f"unsupported feedback action: {action}")
        clean_pid = _clean_uuid(principal_id, "principal_id")
        ts = _as_utc(now) or datetime.now(timezone.utc)
        with self._lock:
            rec = self._rows.get(notification_id.strip())
            if rec is None or rec.principal_id != clean_pid:
                return None
            updated = replace(rec, outcome=outcome, acted_at=ts)
            self._rows[rec.notification_id] = updated
            return updated

    def get_by_notification_id(self, notification_id: str) -> ProactiveFeedbackRecord | None:
        with self._lock:
            return self._rows.get(notification_id.strip())

    def evaluate_bandit(self, *, principal_id: str, topic_key: str, now: datetime) -> BanditTopicState:
        clean_pid = _clean_uuid(principal_id, "principal_id")
        clean_topic = topic_key.strip().lower()[:120]
        ts = _as_utc(now) or datetime.now(timezone.utc)
        self.expire_stale(now=ts)
        with self._lock:
            matches = [r for r in self._rows.values() if r.principal_id == clean_pid and r.topic_key == clean_topic]
        return evaluate_bandit_records(matches, principal_id=clean_pid, topic_key=clean_topic, now=ts)

    def count_delivered_today(self, *, principal_id: str, since_utc: datetime) -> int:
        clean_pid = _clean_uuid(principal_id, "principal_id")
        since = _as_utc(since_utc) or datetime.now(timezone.utc)
        with self._lock:
            return sum(1 for r in self._rows.values() if r.principal_id == clean_pid
                       and r.tier >= 1 and r.created_at >= since and not r.notification_id.startswith("pft_s_"))

    def list_recent(self, *, principal_id: str | None = None, limit: int = 50) -> list[ProactiveFeedbackRecord]:
        with self._lock:
            rows = list(self._rows.values())
        if principal_id is not None:
            clean_pid = _clean_uuid(principal_id, "principal_id")
            rows = [r for r in rows if r.principal_id == clean_pid]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return rows[: max(1, min(int(limit), 200))]


__all__ = [
    "ACTION_TO_OUTCOME", "BanditTopicState", "FeedbackScope",
    "InMemoryProactiveFeedbackStore", "PostgresProactiveFeedbackStore",
    "ProactiveFeedbackRecord", "ProactiveFeedbackStore",
    "VALID_FEEDBACK_OUTCOMES", "evaluate_bandit_records", "proactive_feedback_table",
]
