"""Small Core ledger for exactly-once owner approval of an AgentMail draft."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection, Engine

from eva.adapters.postgres.scope import set_local_scope


def agentmail_draft_table(metadata: sa.MetaData) -> sa.Table:
    return sa.Table(
        "agentmail_drafts", metadata,
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("installation_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("principal_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("draft_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("turn_sha256", sa.String(64), nullable=False),
        sa.Column("sender", sa.String(240), nullable=False),
        sa.Column("binding_sha256", sa.String(64), nullable=False),
        sa.Column("subject", sa.String(200)),
        sa.Column("body_text", sa.Text),
        sa.Column("recipient", sa.String(254)),
        sa.Column("review_id", postgresql.UUID(as_uuid=True)),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("expires_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("provider_message_id", sa.String(512)),
        sa.UniqueConstraint("tenant_id", "installation_id", "principal_id", "turn_sha256",
                            name="uq_agentmail_drafts_owner_turn"),
        sa.CheckConstraint(
            "state IN ('draft','submitting','accepted','uncertain','cancelled','expired')",
            name="ck_agentmail_drafts_state",
        ),
        schema="eva_core",
    )


_drafts = agentmail_draft_table(sa.MetaData())
_LIFETIME = timedelta(minutes=15)
_RECEIPT_WINDOW = timedelta(hours=25)


@dataclass(frozen=True)
class AgentMailOwner:
    tenant_id: str
    installation_id: str
    principal_id: str


class PostgresAgentMailDrafts:
    """Atomic state changes, with provider I/O deliberately outside transactions."""

    def __init__(self, engine: Engine, owner: AgentMailOwner) -> None:
        self.engine = engine
        self.owner = owner
        self.scope = {name: UUID(getattr(owner, name)) for name in (
            "tenant_id", "installation_id", "principal_id")}
        self.where = sa.and_(*(getattr(_drafts.c, name) == value
                              for name, value in self.scope.items()))

    def _apply(self, conn: Connection) -> None:
        conn.exec_driver_sql("SET LOCAL ROLE eva_runtime")
        set_local_scope(conn, tenant_id=self.owner.tenant_id,
                        installation_id=self.owner.installation_id)
        conn.execute(sa.text("SELECT set_config('eva.agentmail_principal_id', :value, true)"),
                     {"value": self.owner.principal_id})

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _sweep(self, conn: Connection, now: datetime) -> None:
        conn.execute(_drafts.delete().where(self.where, _drafts.c.expires_at <= now - _RECEIPT_WINDOW))
        conn.execute(_drafts.update().where(
            self.where, _drafts.c.expires_at <= now, _drafts.c.state.in_(("draft", "submitting"))
        ).values(state=sa.case((_drafts.c.state == "submitting", "uncertain"), else_="expired"),
                 body_text=None, subject=None, recipient=None, review_id=None))

    def stage(self, *, draft_id: UUID, turn_sha256: str, sender: str, binding_sha256: str,
              subject: str, body_text: str) -> dict[str, Any]:
        now = self._now()
        with self.engine.begin() as conn:
            self._apply(conn)
            self._sweep(conn, now)
            conn.execute(postgresql.insert(_drafts).values(
                **self.scope, draft_id=draft_id, turn_sha256=turn_sha256, sender=sender,
                binding_sha256=binding_sha256, subject=subject, body_text=body_text,
                state="draft", created_at=now, expires_at=now + _LIFETIME,
            ).on_conflict_do_nothing(constraint="uq_agentmail_drafts_owner_turn"))
            row = conn.execute(sa.select(_drafts).where(
                self.where, _drafts.c.turn_sha256 == turn_sha256)).mappings().one()
            return dict(row)

    def current(self, draft_id: UUID) -> dict[str, Any] | None:
        with self.engine.begin() as conn:
            self._apply(conn)
            self._sweep(conn, self._now())
            row = conn.execute(sa.select(_drafts).where(
                self.where, _drafts.c.draft_id == draft_id)).mappings().one_or_none()
            return None if row is None else dict(row)

    def latest(self, binding_sha256: str) -> UUID | None:
        with self.engine.begin() as conn:
            self._apply(conn)
            self._sweep(conn, self._now())
            return conn.scalar(sa.select(_drafts.c.draft_id).where(
                self.where, _drafts.c.binding_sha256 == binding_sha256,
            ).order_by(_drafts.c.created_at.desc()).limit(1))

    def select_recipient(self, draft_id: UUID, recipient: str,
                         binding_sha256: str) -> dict[str, Any] | None:
        now = self._now()
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(_drafts.update().where(
                self.where, _drafts.c.draft_id == draft_id, _drafts.c.state == "draft",
                _drafts.c.expires_at > now, _drafts.c.binding_sha256 == binding_sha256,
            ).values(recipient=recipient, review_id=uuid4()).returning(*_drafts.c)).mappings().one_or_none()
            return None if row is None else dict(row)

    def claim(self, draft_id: UUID, review_id: UUID, binding_sha256: str) -> dict[str, Any] | None:
        now = self._now()
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(_drafts.update().where(
                self.where, _drafts.c.draft_id == draft_id, _drafts.c.state == "draft",
                _drafts.c.expires_at > now, _drafts.c.binding_sha256 == binding_sha256,
                _drafts.c.review_id == review_id, _drafts.c.recipient.is_not(None),
            ).values(state="submitting").returning(*_drafts.c)).mappings().one_or_none()
            return None if row is None else dict(row)

    def release_unsent(self, draft_id: UUID, review_id: UUID, binding_sha256: str) -> None:
        """Only for the claimant before provider I/O. Require a fresh recipient check."""
        with self.engine.begin() as conn:
            self._apply(conn)
            conn.execute(_drafts.update().where(
                self.where, _drafts.c.draft_id == draft_id, _drafts.c.state == "submitting",
                _drafts.c.binding_sha256 == binding_sha256, _drafts.c.review_id == review_id,
            ).values(state="draft", recipient=None, review_id=None))

    def cancel(self, draft_id: UUID, review_id: UUID | None) -> bool:
        with self.engine.begin() as conn:
            self._apply(conn)
            row = conn.execute(_drafts.update().where(
                self.where, _drafts.c.draft_id == draft_id, _drafts.c.state == "draft",
                _drafts.c.review_id == review_id,
            ).values(state="cancelled", body_text=None, subject=None,
                     recipient=None, review_id=None).returning(_drafts.c.draft_id)).scalar_one_or_none()
            return row is not None

    def finish(self, draft_id: UUID, message_id: str | None, *, rejected: bool = False) -> None:
        if rejected and message_id is not None:
            raise ValueError("A rejected message cannot have an acceptance receipt")
        state = "cancelled" if rejected else "accepted" if message_id else "uncertain"
        with self.engine.begin() as conn:
            self._apply(conn)
            conn.execute(_drafts.update().where(
                self.where, _drafts.c.draft_id == draft_id, _drafts.c.state == "submitting",
            ).values(state=state, provider_message_id=message_id,
                     body_text=None, subject=None, recipient=None, review_id=None))
