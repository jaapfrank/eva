"""Durable two-sided Telegram account pairing on Eva's operational timeline."""

from __future__ import annotations

from eva.application.task_runtime import engine

from datetime import UTC, datetime
from typing import Callable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from eva.adapters.postgres.current_catalog import metadata

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    operational_checkpoints,
    operational_events,
    PostgresOperationalTimeline,
    TimelineScope,
)
from eva.application.telegram_pairing import (
    TelegramDynamicBinding,
    TelegramPairingChallenge,
)
from eva.application.telegram_ingress import TelegramPrincipalBindings
from eva.contracts.base import JsonValue


class PostgresPrivateTelegramRecipient:
    """Combine current owner authority with the server-trusted private Telegram route."""

    def __init__(self, engine: Engine, scope: TimelineScope, *, owner: UUID,
                 binding: UUID, bindings: Callable[[], TelegramPrincipalBindings]) -> None:
        self._engine, self._scope = engine, scope
        self._owner, self._binding, self._bindings = owner, binding, bindings

    def current_chat_id(self, *, now: datetime) -> str:
        if now.tzinfo is None:
            raise ValueError("recipient check requires an aware timestamp")
        alias = self._bindings().private_bridge_principal(
            principal_id=str(self._owner), principal_binding_id=self._binding,
        )
        if alias is None:
            raise RuntimeError("private Telegram owner binding is unavailable")
        bindings = metadata.tables["eva_core.principal_bindings"]
        people = metadata.tables["eva_core.principals"]
        with self._engine.begin() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            PostgresOperationalTimeline(self._engine, self._scope)._scope(connection)
            owner = connection.scalar(sa.select(bindings.c.principal_id).join(
                people, sa.and_(people.c.tenant_id == bindings.c.tenant_id,
                                people.c.principal_id == bindings.c.principal_id),
            ).where(
                bindings.c.tenant_id == self._scope.tenant_id,
                bindings.c.principal_binding_id == self._binding,
                bindings.c.principal_id == self._owner,
                bindings.c.status == "verified", people.c.status == "active",
                sa.or_(
                    sa.and_(bindings.c.provider_id == "telegram", bindings.c.channel_id == "private"),
                    sa.and_(bindings.c.provider_id == "eva-dashboard", bindings.c.channel_id == "owner-local"),
                ),
                bindings.c.verified_at <= now,
                bindings.c.retention_until > now, people.c.retention_until > now,
            ))
        if owner != self._owner:
            raise RuntimeError("private Telegram owner binding is not current")
        return alias.removeprefix("telegram:")


class PostgresTelegramPairingStore:
    """Only a private-DM code confirmed by another known account creates a binding."""

    def __init__(
        self,
        engine: Engine,
        *,
        tenant_id: str,
        installation_id: str,
        trusted_bindings: TelegramPrincipalBindings,
        bindings_reader: Callable[[], TelegramPrincipalBindings] | None = None,
    ) -> None:
        if not tenant_id.strip() or not installation_id.strip():
            raise ValueError("Telegram pairing store scope is required")
        self._timeline = PostgresOperationalTimeline(engine, TimelineScope.for_installation(tenant_id, installation_id))
        self._trusted_bindings = trusted_bindings
        self._bindings_reader = bindings_reader

    @staticmethod
    def _binding_thread(telegram_user_id: int) -> str:
        if telegram_user_id < 1:
            raise ValueError("Telegram pairing user is invalid")
        return f"telegram-dynamic-binding:{telegram_user_id}"

    def start(
        self, challenge: TelegramPairingChallenge, *, update_id: int, now: datetime
    ) -> TelegramPairingChallenge:
        return engine().telegram_pair_start(globals(), self, challenge, update_id, now)

    def confirm(
        self,
        code: str,
        *,
        confirmer_user_id: int,
        confirmer_chat_id: str,
        now: datetime,
    ) -> TelegramDynamicBinding | None:
        return engine().telegram_pair_confirm(
            globals(), self, code, confirmer_user_id, confirmer_chat_id, now)

    def resolve(self, *, telegram_user_id: int, chat_id: str) -> str | None:
        if telegram_user_id < 1 or chat_id != str(telegram_user_id):
            return None
        binding = self._binding_for(telegram_user_id)
        return None if binding is None else binding.principal_id

    def _find_challenge_thread(self, code: str) -> str | None:
        code_sha256 = TelegramPairingChallenge(
            code=code,
            requested_user_id=1,
            requested_chat_id="1",
            expires_at=datetime(2000, 1, 1, tzinfo=UTC),
        ).code_sha256
        # Preserve the latest-256 window and order while fetching only the
        # matching first event. Avoid up to 256 additional SQL transactions.
        scope = self._timeline._scope_value
        c, e = operational_checkpoints.c, operational_events.c
        recent = sa.select(c.thread_id, c.updated_at).where(
            c.tenant_id == scope.tenant_id, c.installation_id == scope.installation_id,
            c.thread_id.startswith("telegram-pairing-request:"),
        ).order_by(c.updated_at.desc(), c.thread_id).limit(256).subquery()
        query = sa.select(recent.c.thread_id).join(operational_events, sa.and_(
            e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
            e.thread_id == recent.c.thread_id, e.sequence == 1,
        )).where(e.payload["data"]["code_sha256"].astext == code_sha256).order_by(
            recent.c.updated_at.desc(), recent.c.thread_id).limit(1)
        with self._timeline._engine.begin() as conn:
            self._timeline.apply_scope(conn)
            return conn.scalar(query)

    def _create_binding(self, binding: TelegramDynamicBinding, *, now: datetime) -> None:
        thread_id = self._binding_thread(binding.telegram_user_id)
        data: dict[str, JsonValue] = {
            "principal_id": binding.principal_id,
            "telegram_user_id": binding.telegram_user_id,
        }
        try:
            self._timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"{thread_id}:bound",
                operation_id=f"telegram-dynamic-binding:{binding.telegram_user_id}",
                occurred_at=now,
                data=data,
                event_type="TELEGRAM_DYNAMIC_BINDING_CREATED",
                phase="bound",
                status="completed",
            )
        except CheckpointConflict:
            existing = self._binding_for(binding.telegram_user_id)
            if existing != binding:
                raise RuntimeError("Telegram account is already bound to another person") from None

    def _binding_for(self, telegram_user_id: int) -> TelegramDynamicBinding | None:
        events = self._timeline.events(self._binding_thread(telegram_user_id))
        return engine().telegram_dynamic(events, telegram_user_id, TelegramDynamicBinding)


__all__ = ["PostgresTelegramPairingStore"]
