"""Explicit per-person consent boundary for Telegram group memory."""

from __future__ import annotations

from eva.application.task_runtime import engine

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta  # noqa: F401 - native consent expiry
import re
from typing import Protocol

from eva.application.memory_audience import TelegramGroupConsentReference


_PRINCIPAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
_MAXIMUM_DURATION_SECONDS = 31 * 24 * 60 * 60
_GROUP = re.compile(r"^-[0-9]{1,31}$")
_CONSENT_COMMAND = re.compile(
    r"^/share\s+(-[0-9]{1,31})(?:\s+([1-9]|[12][0-9]|3[01])d)?$"
)
_REVOKE_COMMAND = re.compile(r"^/stop-sharing\s+(-[0-9]{1,31})$")


@dataclass(frozen=True, slots=True)
class TelegramGroupConsent:
    """A person may expose only their own group contributions, for a bounded time."""

    group_chat_id: str
    principal_id: str
    granted_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        engine().telegram_consent(globals(), self)

    def permits(self, *, principal_id: str, group_chat_id: str, now: datetime) -> bool:
        return engine().telegram_permits(self, principal_id, group_chat_id, now, UTC)


class TelegramGroupConsentStorePort(Protocol):
    """Append-only consent state; group messages must fail closed without it."""

    def grant(
        self, consent: TelegramGroupConsent, *, operation_id: str
    ) -> TelegramGroupConsent: ...

    def revoke(
        self,
        *,
        principal_id: str,
        group_chat_id: str,
        operation_id: str,
        now: datetime,
    ) -> bool: ...

    def permits(
        self, *, principal_id: str, group_chat_id: str, now: datetime
    ) -> bool: ...

    def active_reference(
        self, *, principal_id: str, group_chat_id: str, now: datetime
    ) -> TelegramGroupConsentReference | None: ...


class TelegramGroupConsentResponder:
    """Private-chat command parser. The worker supplies the trusted identity check."""

    def __init__(self, store: TelegramGroupConsentStorePort) -> None:
        self._store = store

    def handle(
        self,
        *,
        text: str,
        principal_id: str,
        allowed_group_chat_ids: tuple[str, ...],
        operation_id: str,
        now: datetime,
    ) -> str | None:
        return engine().telegram_consent_command(
            globals(), self._store, text, principal_id, allowed_group_chat_ids, operation_id, now)

    def permits(self, *, principal_id: str, group_chat_id: str, now: datetime) -> bool:
        return self._store.permits(
            principal_id=principal_id, group_chat_id=group_chat_id, now=now
        )

    def active_reference(
        self, *, principal_id: str, group_chat_id: str, now: datetime
    ) -> TelegramGroupConsentReference | None:
        """Return the live durable grant, never a caller-supplied reference."""

        return self._store.active_reference(
            principal_id=principal_id, group_chat_id=group_chat_id, now=now
        )


__all__ = [
    "TelegramGroupConsent",
    "TelegramGroupConsentResponder",
    "TelegramGroupConsentStorePort",
]
