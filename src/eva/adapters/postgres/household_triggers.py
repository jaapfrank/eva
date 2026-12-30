"""PostgreSQL store and schema for EvaHeartbeat (`eva_core.household_triggers`)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import wraps
from threading import RLock
from typing import Any, Callable, Protocol
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection, Engine

from eva.adapters.postgres.heartbeat_claim import (
    CLAIM_TIMEOUT, can_reclaim, cancel_pending, latest_outcome, reserve, spent_once, transition,
)
from eva.adapters.postgres.scope import set_local_scope

VALID_TRIGGER_KINDS = frozenset(
    {"cron", "one_shot", "agentmail", "calendar", "webhook", "ha_state", "arrival"}
)
VALID_EXECUTION_MODES = frozenset({"deterministic", "agent"})
VALID_TRIGGER_STATUSES = frozenset({"active", "paused", "completed"})
_MAX_SEEN_FINGERPRINTS = 32


def household_triggers_table(metadata: sa.MetaData) -> sa.Table:
    """Define the tenant/installation-scoped `eva_core.household_triggers` table."""
    return sa.Table(
        "household_triggers",
        metadata,
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("installation_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("trigger_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("principal_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("trigger_kind", sa.String(24), nullable=False),
        sa.Column("execution_mode", sa.String(16), nullable=False, server_default="deterministic"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("timezone_name", sa.String(64), nullable=False, server_default="Europe/Amsterdam"),
        sa.Column("cron_expr", sa.String(100), nullable=True),
        sa.Column("fire_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("match_config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("action_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("pending_since", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_event_fingerprint", sa.String(128), nullable=True),
        sa.Column("last_fired_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("fire_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.CheckConstraint(
            "trigger_kind IN ('cron','one_shot','agentmail','calendar','webhook','ha_state','arrival')",
            name="ck_household_triggers_kind",
        ),
        sa.CheckConstraint("execution_mode IN ('deterministic','agent')", name="ck_household_triggers_mode"),
        sa.CheckConstraint("status IN ('active','paused','completed')", name="ck_household_triggers_status"),
        sa.Index("ix_household_triggers_due", "tenant_id", "installation_id", "status", "trigger_kind", "fire_at"),
        sa.Index("ix_household_triggers_principal", "tenant_id", "installation_id", "principal_id", "status"),
        schema="eva_core",
    )


_triggers = household_triggers_table(sa.MetaData())


@dataclass(frozen=True, slots=True)
class TriggerScope:
    tenant_id: str
    installation_id: str


@dataclass(frozen=True, slots=True)
class HouseholdTrigger:
    tenant_id: str
    installation_id: str
    trigger_id: str
    principal_id: str
    name: str
    trigger_kind: str
    execution_mode: str = "deterministic"
    status: str = "active"
    timezone_name: str = "Europe/Amsterdam"
    cron_expr: str | None = None
    fire_at: datetime | None = None
    match_config: dict[str, Any] = field(default_factory=dict)
    action_payload: dict[str, Any] = field(default_factory=dict)
    pending_since: datetime | None = None
    last_event_fingerprint: str | None = None
    last_fired_at: datetime | None = None
    fire_count: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class HouseholdTriggerStore(Protocol):
    def add_trigger(
        self, *, principal_id: str, name: str, trigger_kind: str, execution_mode: str = "deterministic",
        timezone_name: str = "Europe/Amsterdam", cron_expr: str | None = None, fire_at: datetime | None = None,
        match_config: dict[str, Any] | None = None, action_payload: dict[str, Any] | None = None,
        now: datetime | None = None, trigger_id: str | None = None,
    ) -> HouseholdTrigger: ...

    def get_trigger(self, trigger_id: str) -> HouseholdTrigger | None: ...

    def advance_fire(self, claim: HouseholdTrigger, expected: str, outcome: str, *, now: datetime) -> bool: ...

    def list_triggers(
        self, *, principal_id: str | None = None, status: str | None = None, trigger_kind: str | None = None
    ) -> list[HouseholdTrigger]: ...

    def reschedule(self, expected: HouseholdTrigger, *, fire_at: datetime, cron_expr: str | None,
                   timezone_name: str, now: datetime) -> HouseholdTrigger | None: ...

    def set_status(
        self, trigger_id: str, status: str, *, principal_id: str | None = None, now: datetime | None = None,
        fire_at: datetime | None = None, update_fire_at: bool = False,
        expected: HouseholdTrigger | None = None,
    ) -> HouseholdTrigger | None: ...

    def remove_trigger(self, trigger_id: str, *, principal_id: str | None = None) -> bool: ...

    def claim_due_time_triggers(
        self, now: datetime, compute_next_fire: Callable[[HouseholdTrigger, datetime], datetime | None], *, limit: int = 32
    ) -> list[HouseholdTrigger]: ...

    def record_event_fire(
        self, trigger_id: str, *, fingerprint: str, now: datetime, complete: bool = False,
        expected: HouseholdTrigger | None = None
    ) -> HouseholdTrigger | None: ...

    def update_pending_since(
        self, trigger_id: str, *, pending_since: datetime | None, now: datetime,
        expected: HouseholdTrigger, observation: dict[str, Any]
    ) -> HouseholdTrigger | None: ...


def _validate(trigger_kind: str, execution_mode: str, status: str) -> None:
    if trigger_kind not in VALID_TRIGGER_KINDS:
        raise ValueError(f"Unsupported trigger_kind: {trigger_kind}")
    if execution_mode not in VALID_EXECUTION_MODES:
        raise ValueError(f"Unsupported execution_mode: {execution_mode}")
    if status not in VALID_TRIGGER_STATUSES:
        raise ValueError(f"Unsupported status: {status}")


def _parse_uuid(raw: str | None) -> UUID | None:
    if raw is None:
        return None
    try:
        return UUID(str(raw))
    except ValueError:
        return None


def _seen_ring(match_config: dict[str, Any], last_fp: str | None) -> list[str]:
    raw = match_config.get("_seen_fps")
    seen = [str(x) for x in raw if isinstance(x, str)] if isinstance(raw, list) else []
    if last_fp and last_fp not in seen:
        seen.append(last_fp)
    return seen[-_MAX_SEEN_FINGERPRINTS:]


def _append_seen(match_config: dict[str, Any], fp: str) -> dict[str, Any]:
    cfg = dict(match_config or {})
    seen = _seen_ring(cfg, None)
    seen.append(fp)
    cfg["_seen_fps"] = seen[-_MAX_SEEN_FINGERPRINTS:]
    return cfg


def _time_claim(trig: HouseholdTrigger, now: datetime, compute_next_fire: Callable) -> dict[str, Any] | None:
    if can_reclaim(trig, now):
        cfg = reserve(trig.match_config, trig.status == "paused", reclaim=True)
        # Coalesce elapsed cron slots as on a normal late tick. Never send
        # two reminders back-to-back while recovering the old reservation.
        fire_at = trig.fire_at
        if trig.trigger_kind == "cron" and fire_at and fire_at <= now:
            fire_at = compute_next_fire(trig, now)
        return {"match_config": cfg, "last_fired_at": now, "updated_at": now, "fire_at": fire_at}
    slot_fp = f"time:{(trig.fire_at or now).isoformat()}"
    if trig.last_event_fingerprint == slot_fp:
        return None
    next_fire = compute_next_fire(trig, now) if trig.trigger_kind == "cron" else None
    return dict(
        status="paused" if next_fire is None else "active", fire_at=next_fire,
        match_config=reserve(trig.match_config, next_fire is None),
        last_event_fingerprint=slot_fp, last_fired_at=now,
        fire_count=trig.fire_count + 1, updated_at=now,
    )


def _row_to_trigger(row: Any) -> HouseholdTrigger:
    return HouseholdTrigger(
        tenant_id=str(row["tenant_id"]), installation_id=str(row["installation_id"]),
        trigger_id=str(row["trigger_id"]), principal_id=str(row["principal_id"]),
        name=str(row["name"]), trigger_kind=str(row["trigger_kind"]),
        execution_mode=str(row["execution_mode"]), status=str(row["status"]),
        timezone_name=str(row["timezone_name"]), cron_expr=row["cron_expr"],
        fire_at=row["fire_at"], match_config=dict(row["match_config"] or {}),
        action_payload=dict(row["action_payload"] or {}), pending_since=row["pending_since"],
        last_event_fingerprint=row["last_event_fingerprint"], last_fired_at=row["last_fired_at"],
        fire_count=int(row["fire_count"] or 0), created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _reset_condition(config: dict[str, Any], status: str, now: datetime) -> dict[str, Any]:
    if status == "active" and config.get("for_seconds"):
        config = {**config, "_condition_after": now.isoformat()}
    if status == "paused":
        config = cancel_pending(config)
    if config.get("_condition", {}).get("status") in ("waiting", "uncertain"):
        return {**config, "_condition": {"status": "cancelled", "checked_at": now.isoformat()}}
    return config


class PostgresHouseholdTriggerStore:
    """Synchronous SQLAlchemy 2.0 + psycopg v3 store with strict RLS and FOR UPDATE SKIP LOCKED."""

    def __init__(self, engine: Engine, scope: TriggerScope) -> None:
        self.engine = engine
        self.scope = scope
        self._tenant_uuid = UUID(scope.tenant_id)
        self._install_uuid = UUID(scope.installation_id)
        self._where = sa.and_(_triggers.c.tenant_id == self._tenant_uuid, _triggers.c.installation_id == self._install_uuid)

    def _apply(self, conn: Connection) -> None:
        conn.exec_driver_sql("SET LOCAL ROLE eva_runtime")
        set_local_scope(conn, tenant_id=str(self._tenant_uuid), installation_id=str(self._install_uuid))

    def add_trigger(
        self, *, principal_id: str, name: str, trigger_kind: str, execution_mode: str = "deterministic",
        timezone_name: str = "Europe/Amsterdam", cron_expr: str | None = None, fire_at: datetime | None = None,
        match_config: dict[str, Any] | None = None, action_payload: dict[str, Any] | None = None,
        now: datetime | None = None, trigger_id: str | None = None,
    ) -> HouseholdTrigger:
        _validate(trigger_kind, execution_mode, "active")
        ts = now or datetime.now(timezone.utc)
        tid = UUID(trigger_id) if trigger_id else uuid4()
        values = {
            "tenant_id": self._tenant_uuid, "installation_id": self._install_uuid,
            "trigger_id": tid, "principal_id": UUID(principal_id),
            "name": name.strip()[:160], "trigger_kind": trigger_kind, "execution_mode": execution_mode,
            "status": "active", "timezone_name": timezone_name.strip()[:64] or "Europe/Amsterdam",
            "cron_expr": cron_expr.strip()[:100] if cron_expr else None, "fire_at": fire_at,
            "match_config": dict(match_config or {}), "action_payload": dict(action_payload or {}),
            "pending_since": None, "last_event_fingerprint": None, "last_fired_at": None,
            "fire_count": 0, "created_at": ts, "updated_at": ts,
        }
        with self.engine.begin() as conn:
            self._apply(conn)
            conn.execute(_triggers.insert().values(**values))
            row = conn.execute(sa.select(_triggers).where(self._where, _triggers.c.trigger_id == tid)).mappings().one()
            return _row_to_trigger(row)

    def get_trigger(self, trigger_id: str) -> HouseholdTrigger | None:
        tid = _parse_uuid(trigger_id)
        if tid is None:
            return None
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(sa.select(_triggers).where(self._where, _triggers.c.trigger_id == tid)).mappings().one_or_none()
            return None if row is None else _row_to_trigger(row)

    def list_triggers(
        self, *, principal_id: str | None = None, status: str | None = None, trigger_kind: str | None = None
    ) -> list[HouseholdTrigger]:
        clauses = [self._where]
        if principal_id is not None:
            pid = _parse_uuid(principal_id)
            if pid is None:
                return []
            clauses.append(_triggers.c.principal_id == pid)
        if status is not None:
            clauses.append(_triggers.c.status == status)
        if trigger_kind is not None:
            clauses.append(_triggers.c.trigger_kind == trigger_kind)
        with self.engine.begin() as conn:
            self._apply(conn)
            rows = conn.execute(sa.select(_triggers).where(*clauses).order_by(_triggers.c.created_at.asc())).mappings().all()
            return [_row_to_trigger(r) for r in rows]

    def personal_day_triggers(self, *, principal_id: str, before: datetime, now: datetime,
                              through: datetime, since: datetime, feedback, chat_id: str) -> list[HouseholdTrigger]:
        """Only upcoming reminders and potential proofs of a recent Telegram delivery."""
        from eva.adapters.postgres.proactive_feedback import PostgresProactiveFeedbackStore

        pid = _parse_uuid(principal_id)
        if pid is None:
            return []
        t = _triggers.c
        scope = (self._where, t.principal_id == pid, t.execution_mode == "deterministic", t.created_at <= before)
        future = sa.select(t.trigger_id).where(
            *scope, t.status == "active", t.trigger_kind.in_(("one_shot", "cron")),
            t.fire_at > now, t.fire_at <= through,
        ).order_by(t.fire_at, t.created_at, t.trigger_id).limit(4)
        match = t.trigger_id.in_(future)
        if feedback is not None:
            # Delivery may lag the actual firing. Bound the delivery time only.
            proof = sa.and_(t.trigger_kind.in_(("one_shot", "cron", "calendar")),
                            t.status.in_(("active", "completed")), t.last_fired_at.is_not(None),
                            t.match_config["_fires"][-1]["state"].astext == "delivered")
            if (type(feedback) is PostgresProactiveFeedbackStore and feedback._engine is self.engine
                    and feedback._tenant_uuid == self._tenant_uuid and feedback._install_uuid == self._install_uuid):
                from eva.adapters.postgres.private_postponement import matches_delivery
                n = feedback._table.c
                # Preserve all ties at the most recent eight before filtering.
                recent = sa.select(n.notification_id, n.created_at, n.channel, n.outcome).where(
                    feedback._scope_where(), n.principal_id == pid, n.created_at >= since,
                ).order_by(n.created_at.desc()).fetch(8, with_ties=True).subquery()
                proof = sa.and_(proof, sa.select(1).where(
                    recent.c.channel == "telegram", recent.c.created_at <= before,
                    recent.c.outcome.in_(("pending", "executed", "expired_ignored")),
                    matches_delivery(t, recent.c.notification_id, chat_id),
                ).correlate(_triggers).exists())
            match = sa.or_(match, proof)
        with self.engine.begin() as conn:
            self._apply(conn)
            rows = conn.execute(sa.select(_triggers).where(*scope, match)
                                .order_by(t.created_at, t.trigger_id)).mappings()
            return [_row_to_trigger(row) for row in rows]

    def reschedule(self, expected: HouseholdTrigger, *, fire_at: datetime, cron_expr: str | None,
                   timezone_name: str, now: datetime) -> HouseholdTrigger | None:
        # Match the entire authorized snapshot under lock, even if a concurrent
        # edit/claim happened within the same clock tick.
        key = _triggers.c.trigger_id == UUID(expected.trigger_id)
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(sa.select(_triggers).where(self._where, key)
                               .with_for_update()).mappings().one_or_none()
            if row is None or _row_to_trigger(row) != expected:
                return None
            changed = conn.execute(_triggers.update().where(self._where, key).values(
                fire_at=fire_at, cron_expr=cron_expr, timezone_name=timezone_name,
                updated_at=now).returning(_triggers)).mappings().one()
            return _row_to_trigger(changed)

    def set_status(
        self, trigger_id: str, status: str, *, principal_id: str | None = None, now: datetime | None = None,
        fire_at: datetime | None = None, update_fire_at: bool = False,
        expected: HouseholdTrigger | None = None,
    ) -> HouseholdTrigger | None:
        _validate("cron", "deterministic", status)
        tid = _parse_uuid(trigger_id)
        if tid is None:
            return None
        clauses = [self._where, _triggers.c.trigger_id == tid]
        if principal_id is not None:
            pid = _parse_uuid(principal_id)
            if pid is None:
                return None
            clauses.append(_triggers.c.principal_id == pid)
        vals: dict[str, Any] = {"status": status, "pending_since": None, "updated_at": now or datetime.now(timezone.utc)}
        if update_fire_at:
            vals["fire_at"] = fire_at
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(sa.select(_triggers).where(*clauses).with_for_update()).mappings().one_or_none()
            if row is None:
                return None
            if expected is not None and _row_to_trigger(row) != expected:
                return None
            if status == "active" and spent_once(_row_to_trigger(row)):
                return None
            vals["match_config"] = _reset_condition(row["match_config"], status, vals["updated_at"])
            res = conn.execute(_triggers.update().where(*clauses).values(**vals).returning(_triggers)).mappings().one_or_none()
            return None if res is None else _row_to_trigger(res)

    def remove_trigger(self, trigger_id: str, *, principal_id: str | None = None) -> bool:
        tid = _parse_uuid(trigger_id)
        if tid is None:
            return False
        clauses = [self._where, _triggers.c.trigger_id == tid]
        if principal_id is not None:
            pid = _parse_uuid(principal_id)
            if pid is None:
                return False
            clauses.append(_triggers.c.principal_id == pid)
        with self.engine.begin() as conn:
            self._apply(conn)
            return int(conn.execute(_triggers.delete().where(*clauses)).rowcount or 0) > 0

    def claim_due_time_triggers(
        self, now: datetime, compute_next_fire: Callable[[HouseholdTrigger, datetime], datetime | None], *, limit: int = 32
    ) -> list[HouseholdTrigger]:
        claimed: list[HouseholdTrigger] = []
        with self.engine.begin() as conn:
            self._apply(conn)
            last_state = _triggers.c.match_config["_fires"][-1]["state"].astext
            stmt = (
                sa.select(_triggers)
                .where(
                    self._where, _triggers.c.trigger_kind.in_(("cron", "one_shot")),
                    sa.or_(
                        sa.and_(
                            _triggers.c.status == "active", _triggers.c.fire_at <= now,
                            last_state.is_distinct_from("claimed"),
                        ),
                        sa.and_(
                            _triggers.c.status.in_(("active", "paused")),
                            _triggers.c.last_fired_at <= now - CLAIM_TIMEOUT,
                            last_state == "claimed",
                        ),
                    ),
                )
                .order_by(_triggers.c.fire_at.asc()).limit(limit).with_for_update(skip_locked=True)
            )
            for row in conn.execute(stmt).mappings().all():
                trig = _row_to_trigger(row)
                update = _triggers.update().where(self._where, _triggers.c.trigger_id == UUID(trig.trigger_id))
                try:
                    values = _time_claim(trig, now, compute_next_fire)
                except ValueError:
                    conn.execute(update.values(status="paused", updated_at=now))
                    continue
                if values is None:
                    continue
                updated = conn.execute(update.values(**values).returning(_triggers)).mappings().one()
                claimed.append(_row_to_trigger(updated))
        return claimed

    def record_event_fire(
        self, trigger_id: str, *, fingerprint: str, now: datetime, complete: bool = False,
        expected: HouseholdTrigger | None = None
    ) -> HouseholdTrigger | None:
        tid = _parse_uuid(trigger_id)
        if tid is None:
            return None
        fp = fingerprint.strip()[:128]
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(
                sa.select(_triggers)
                .where(self._where, _triggers.c.trigger_id == tid, _triggers.c.status == "active")
                .with_for_update(skip_locked=True)
            ).mappings().one_or_none()
            if row is None:
                return None
            trig = _row_to_trigger(row)
            if expected is not None and trig != expected:
                return None
            if fp in _seen_ring(trig.match_config, trig.last_event_fingerprint):
                return None
            new_cfg = reserve(_append_seen(trig.match_config, fp), complete)
            if expected is not None:
                new_cfg["_condition"] = {"status": "confirmed", "checked_at": now.isoformat()}
            updated = conn.execute(
                _triggers.update()
                .where(self._where, _triggers.c.trigger_id == tid, _triggers.c.status == "active")
                .values(
                    status="paused" if complete else "active", pending_since=None,
                    match_config=new_cfg, last_event_fingerprint=fp, last_fired_at=now,
                    fire_count=_triggers.c.fire_count + 1, updated_at=now,
                )
                .returning(_triggers)
            ).mappings().one_or_none()
            return None if updated is None else _row_to_trigger(updated)

    def update_pending_since(
        self, trigger_id: str, *, pending_since: datetime | None, now: datetime,
        expected: HouseholdTrigger, observation: dict[str, Any]
    ) -> HouseholdTrigger | None:
        tid = _parse_uuid(trigger_id)
        if tid is None:
            return None
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(
                _triggers.update()
                .where(self._where, _triggers.c.trigger_id == tid, _triggers.c.status == "active")
                .where(_triggers.c.match_config == expected.match_config,
                       _triggers.c.pending_since.is_not_distinct_from(expected.pending_since),
                       _triggers.c.updated_at == expected.updated_at)
                .values(pending_since=pending_since, updated_at=now,
                        match_config={**expected.match_config, "_condition": observation})
                .returning(_triggers)
            ).mappings().one_or_none()
            return None if row is None else _row_to_trigger(row)

    def advance_fire(self, claim: HouseholdTrigger, expected: str, outcome: str, *, now: datetime) -> bool:
        with self.engine.begin() as conn:
            self._apply(conn)
            where = sa.and_(self._where, _triggers.c.trigger_id == UUID(claim.trigger_id))
            row = conn.execute(sa.select(_triggers).where(where).with_for_update()).mappings().one_or_none()
            values = transition(_row_to_trigger(row), claim, expected, outcome, now) if row else None
            if values is None:
                return False
            conn.execute(_triggers.update().where(where).values(**values))
            return True


def _locked(method: Callable) -> Callable:
    @wraps(method)
    def locked(self: InMemoryHouseholdTriggerStore, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)
    return locked


class InMemoryHouseholdTriggerStore:
    """In-memory store with identical semantics for fast CI/unit tests."""

    def __init__(self, scope: TriggerScope | None = None) -> None:
        self.scope = scope or TriggerScope(
            tenant_id="00000000-0000-0000-0000-000000000001",
            installation_id="00000000-0000-0000-0000-000000000002",
        )
        self._lock = RLock()
        self._rows: dict[str, HouseholdTrigger] = {}

    @_locked
    def add_trigger(
        self, *, principal_id: str, name: str, trigger_kind: str, execution_mode: str = "deterministic",
        timezone_name: str = "Europe/Amsterdam", cron_expr: str | None = None, fire_at: datetime | None = None,
        match_config: dict[str, Any] | None = None, action_payload: dict[str, Any] | None = None,
        now: datetime | None = None, trigger_id: str | None = None,
    ) -> HouseholdTrigger:
        _validate(trigger_kind, execution_mode, "active")
        ts = now or datetime.now(timezone.utc)
        tid = trigger_id or str(uuid4())
        item = HouseholdTrigger(
            tenant_id=self.scope.tenant_id, installation_id=self.scope.installation_id,
            trigger_id=tid, principal_id=str(principal_id), name=name.strip()[:160],
            trigger_kind=trigger_kind, execution_mode=execution_mode, status="active",
            timezone_name=timezone_name.strip()[:64] or "Europe/Amsterdam",
            cron_expr=cron_expr.strip()[:100] if cron_expr else None, fire_at=fire_at,
            match_config=dict(match_config or {}), action_payload=dict(action_payload or {}),
            created_at=ts, updated_at=ts,
        )
        self._rows[tid] = item
        return item

    @_locked
    def get_trigger(self, trigger_id: str) -> HouseholdTrigger | None:
        return self._rows.get(trigger_id)

    @_locked
    def list_triggers(
        self, *, principal_id: str | None = None, status: str | None = None, trigger_kind: str | None = None
    ) -> list[HouseholdTrigger]:
        items = list(self._rows.values())
        if principal_id is not None:
            items = [i for i in items if i.principal_id == str(principal_id)]
        if status is not None:
            items = [i for i in items if i.status == status]
        if trigger_kind is not None:
            items = [i for i in items if i.trigger_kind == trigger_kind]
        return sorted(items, key=lambda i: i.created_at)

    @_locked
    def reschedule(self, expected: HouseholdTrigger, *, fire_at: datetime, cron_expr: str | None,
                   timezone_name: str, now: datetime) -> HouseholdTrigger | None:
        if self._rows.get(expected.trigger_id) != expected:
            return None
        updated = replace(expected, fire_at=fire_at, cron_expr=cron_expr,
                          timezone_name=timezone_name, updated_at=now)
        self._rows[expected.trigger_id] = updated
        return updated

    @_locked
    def set_status(
        self, trigger_id: str, status: str, *, principal_id: str | None = None, now: datetime | None = None,
        fire_at: datetime | None = None, update_fire_at: bool = False,
        expected: HouseholdTrigger | None = None,
    ) -> HouseholdTrigger | None:
        _validate("cron", "deterministic", status)
        item = self._rows.get(trigger_id)
        if item is None or (principal_id is not None and item.principal_id != str(principal_id)):
            return None
        if expected is not None and item != expected:
            return None
        if status == "active" and spent_once(item):
            return None
        at = now or datetime.now(timezone.utc)
        updated = replace(
            item, status=status, pending_since=None,
            match_config=_reset_condition(item.match_config, status, at),
            fire_at=fire_at if update_fire_at else item.fire_at,
            updated_at=at,
        )
        self._rows[trigger_id] = updated
        return updated

    @_locked
    def remove_trigger(self, trigger_id: str, *, principal_id: str | None = None) -> bool:
        item = self._rows.get(trigger_id)
        if item is None or (principal_id is not None and item.principal_id != str(principal_id)):
            return False
        del self._rows[trigger_id]
        return True

    @_locked
    def claim_due_time_triggers(
        self, now: datetime, compute_next_fire: Callable[[HouseholdTrigger, datetime], datetime | None], *, limit: int = 32
    ) -> list[HouseholdTrigger]:
        due = sorted(
            [i for i in self._rows.values() if i.trigger_kind in ("cron", "one_shot") and (
                (i.status == "active" and i.fire_at is not None and i.fire_at <= now
                 and latest_outcome(i, now) != "claimed") or can_reclaim(i, now)
            )],
            key=lambda i: i.fire_at or now,
        )
        claimed: list[HouseholdTrigger] = []
        for trig in due[:limit]:
            try:
                values = _time_claim(trig, now, compute_next_fire)
            except ValueError:
                self._rows[trig.trigger_id] = replace(trig, status="paused", updated_at=now)
                continue
            if values is None:
                continue
            updated = replace(trig, **values)
            self._rows[trig.trigger_id] = updated
            claimed.append(updated)
        return claimed

    @_locked
    def record_event_fire(
        self, trigger_id: str, *, fingerprint: str, now: datetime, complete: bool = False,
        expected: HouseholdTrigger | None = None
    ) -> HouseholdTrigger | None:
        item = self._rows.get(trigger_id)
        fp = fingerprint.strip()[:128]
        if item is None or item.status != "active" or fp in _seen_ring(item.match_config, item.last_event_fingerprint):
            return None
        if expected is not None and item != expected:
            return None
        new_cfg = reserve(_append_seen(item.match_config, fp), complete)
        if expected is not None:
            new_cfg["_condition"] = {"status": "confirmed", "checked_at": now.isoformat()}
        updated = replace(
            item, status="paused" if complete else "active", pending_since=None,
            match_config=new_cfg, last_event_fingerprint=fp,
            last_fired_at=now, fire_count=item.fire_count + 1, updated_at=now,
        )
        self._rows[trigger_id] = updated
        return updated

    @_locked
    def update_pending_since(
        self, trigger_id: str, *, pending_since: datetime | None, now: datetime,
        expected: HouseholdTrigger, observation: dict[str, Any]
    ) -> HouseholdTrigger | None:
        item = self._rows.get(trigger_id)
        if item is None or item.status != "active":
            return None
        if item != expected:
            return None
        updated = replace(item, pending_since=pending_since, updated_at=now,
                          match_config={**item.match_config, "_condition": observation})
        self._rows[trigger_id] = updated
        return updated

    @_locked
    def advance_fire(self, claim: HouseholdTrigger, expected: str, outcome: str, *, now: datetime) -> bool:
        row = self._rows.get(claim.trigger_id)
        values = transition(row, claim, expected, outcome, now) if row else None
        if values is None or row is None:
            return False
        self._rows[claim.trigger_id] = replace(row, **values)
        return True


__all__ = [
    "HouseholdTrigger", "HouseholdTriggerStore", "InMemoryHouseholdTriggerStore",
    "PostgresHouseholdTriggerStore", "TriggerScope", "VALID_EXECUTION_MODES",
    "VALID_TRIGGER_KINDS", "VALID_TRIGGER_STATUSES", "household_triggers_table",
]
