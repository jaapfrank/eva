"""Fail-closed audience admission for private, Telegram-group and household memory.

This module deliberately has no database, Hindsight or connector dependency.
The connector must establish that a group contribution is currently consented
before it creates an admission. Later retention and recall checkpoints carry
this exact audience rather than inferring privacy from a chat identifier.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from eva.application.task_runtime import engine


@dataclass(frozen=True, slots=True)
class TelegramGroupConsentReference:
    """The durable consent operation that authorized one group contribution."""

    principal_id: str
    group_chat_id: str
    operation_id: str

    def __post_init__(self) -> None:
        engine().retention_consent(self, False)


@dataclass(frozen=True, slots=True)
class HouseholdConsentReference:
    """Exact owner mandate for an audit actor's shared household contributions.

    This reference is not a grant by itself. Every admission, retention and
    recall must resolve the current mandate. An audit actor can be a speaker
    device; it must not be presented as an authenticated human identity.
    """

    principal_id: str
    household_id: str
    operation_id: str

    def __post_init__(self) -> None:
        engine().retention_consent(self, True)


@dataclass(frozen=True, slots=True)
class MemoryAudience:
    """The only audience eligible to receive a retained or recalled memory.

    ``principal_id`` remains the author/audit actor.  It is deliberately not
    used as a substitute for the audience: a group contribution has a group
    audience and a durable consent reference, never an implicit personal one.
    """

    kind: Literal["private_person", "telegram_group", "household"]
    audience_id: str
    principal_id: str
    group_chat_id: str | None = None
    consent_ref: TelegramGroupConsentReference | None = None
    household_id: str | None = None
    household_consent_ref: HouseholdConsentReference | None = None

    def __post_init__(self) -> None:
        engine().retention_audience(self)

    @classmethod
    def private_person(cls, *, principal_id: str) -> "MemoryAudience":
        return cls(
            kind="private_person",
            audience_id=f"person:{principal_id}",
            principal_id=principal_id,
        )

    @classmethod
    def telegram_group(
        cls,
        *,
        principal_id: str,
        group_chat_id: str,
        consent_ref: TelegramGroupConsentReference,
    ) -> "MemoryAudience":
        return cls(
            kind="telegram_group",
            audience_id=f"telegram-group:{group_chat_id}",
            principal_id=principal_id,
            group_chat_id=group_chat_id,
            consent_ref=consent_ref,
        )

    @classmethod
    def household(cls, *, principal_id: str, household_id: str,
                  consent_ref: HouseholdConsentReference) -> "MemoryAudience":
        return cls(kind="household", audience_id=f"household:{household_id}",
                   principal_id=principal_id, household_id=household_id,
                   household_consent_ref=consent_ref)


@dataclass(frozen=True, slots=True)
class TelegramMemoryAdmission:
    """A connector-bound decision before a Telegram message reaches memory."""

    audience: MemoryAudience
    chat_id: str

    def __post_init__(self) -> None:
        engine().retention_chat(self.audience, self.chat_id)


def memory_audience_to_wire(audience: MemoryAudience) -> dict[str, str]:
    """Return the complete, canonical audience payload for a durable boundary."""

    return engine().retention_audience_wire(audience)


def memory_audience_from_wire(value: object) -> MemoryAudience:
    """Reject partial or cross-bound audience data at a durable boundary."""

    return engine().retention_audience_parse(value)


def admit_telegram_memory(
    *,
    principal_id: str,
    chat_id: str,
    group_consent_permitted: bool,
    consent_ref: TelegramGroupConsentReference | None = None,
) -> TelegramMemoryAdmission:
    """Return an explicit audience or reject before any memory side effect.

    A group has no private fallback.  ``group_consent_permitted`` is an
    attestation from the durable consent boundary, and its matching timeline
    reference is mandatory for a group admission.
    """

    return engine().retention_admit(principal_id, chat_id, group_consent_permitted, consent_ref)


__all__ = [
    "MemoryAudience",
    "HouseholdConsentReference",
    "TelegramGroupConsentReference",
    "TelegramMemoryAdmission",
    "admit_telegram_memory",
    "memory_audience_from_wire",
    "memory_audience_to_wire",
]
