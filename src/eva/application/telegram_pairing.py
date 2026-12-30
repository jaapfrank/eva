"""Durable-contract primitives for a two-sided Telegram account pairing."""

from __future__ import annotations

from eva.application.task_runtime import engine

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import re
from typing import Protocol


_CODE = re.compile(r"^EVA-[A-Z2-9]{12}$")


@dataclass(frozen=True, slots=True)
class TelegramPairingChallenge:
    code: str
    requested_user_id: int
    requested_chat_id: str
    expires_at: datetime

    def __post_init__(self) -> None:
        engine().telegram_pairing(self, _CODE, UTC)

    @property
    def code_sha256(self) -> str:
        return hashlib.sha256(self.code.encode("ascii")).hexdigest()

    def may_confirm(self, *, user_id: int, chat_id: str, now: datetime) -> bool:
        return user_id != self.requested_user_id and user_id > 0 and chat_id == str(user_id) and now <= self.expires_at


@dataclass(frozen=True, slots=True)
class TelegramDynamicBinding:
    """A binding created by a completed two-sided pairing, never by free text."""

    telegram_user_id: int
    principal_id: str

    def __post_init__(self) -> None:
        if self.telegram_user_id < 1 or not self.principal_id:
            raise ValueError("Telegram dynamic binding is invalid")


class TelegramDynamicBindingResolverPort(Protocol):
    """Resolve a paired Telegram account without granting it chat scopes."""

    def resolve(self, *, telegram_user_id: int, chat_id: str) -> str | None: ...


class TelegramPairingStorePort(TelegramDynamicBindingResolverPort, Protocol):
    """Durable pairing state. Implementations must survive an ingress restart."""

    def start(
        self, challenge: TelegramPairingChallenge, *, update_id: int, now: datetime
    ) -> TelegramPairingChallenge: ...

    def confirm(
        self,
        code: str,
        *,
        confirmer_user_id: int,
        confirmer_chat_id: str,
        now: datetime,
    ) -> TelegramDynamicBinding | None: ...


class TelegramPairingResponder:
    """Deterministic `/link` dialogue; never calls the conversational core."""

    def __init__(self, store: TelegramPairingStorePort, *, derivation_secret: bytes) -> None:
        if len(derivation_secret) < 32:
            raise ValueError("Telegram pairing secret is too short")
        self._store = store
        self._secret = derivation_secret

    def begin(
        self, *, update_id: int, sender_id: int, chat_id: str, now: datetime
    ) -> str | None:
        if chat_id != str(sender_id):
            return None
        challenge = self._store.start(
            TelegramPairingChallenge(
                derive_pairing_code(
                    self._secret, telegram_user_id=sender_id, update_id=update_id
                ),
                sender_id,
                chat_id,
                pairing_expiry(now),
            ),
            update_id=update_id,
            now=now,
        )
        return (
            "Stuur deze koppelcode vanuit een al gekoppeld privéaccount: "
            f"{challenge.code}"
        )

    def confirm(
        self, *, code: str, sender_id: int, chat_id: str, now: datetime
    ) -> str:
        binding = self._store.confirm(
            code,
            confirmer_user_id=sender_id,
            confirmer_chat_id=chat_id,
            now=now,
        )
        if binding is None:
            return "Deze koppelcode kan ik niet bevestigen."
        return "Gekoppeld."


def pairing_expiry(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() != UTC.utcoffset(now) or now.microsecond:
        raise ValueError("Telegram pairing time must be whole-second UTC")
    return now + timedelta(minutes=10)


def derive_pairing_code(
    secret: bytes, *, telegram_user_id: int, update_id: int
) -> str:
    """Recreate a short-lived code after restart without storing it in the ledger."""
    return engine().telegram_pair_code(secret, telegram_user_id, update_id)


__all__ = [
    "TelegramDynamicBinding",
    "TelegramDynamicBindingResolverPort",
    "TelegramPairingChallenge",
    "TelegramPairingStorePort",
    "TelegramPairingResponder",
    "derive_pairing_code",
    "pairing_expiry",
]
