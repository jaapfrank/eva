"""Owner confirmation for one paired Pocket device, independent of voiceprints.

Trusted host callers resolve the real Pocket session to an opaque pairing record.
Telegram ingress must consume matching commands before journalling their raw text.
This module returns no send instructions and grants no dashboard or guest rights.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import hmac
import re
import secrets
from typing import Literal
from uuid import UUID

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    CheckpointState,
    PostgresOperationalTimeline,
    TimelineNotFound,
    external_timeline_scope,
)
from eva.application.conversation import ConversationTurn
from eva.application.pocket_browser import PocketBrowserRejected
from eva.application.telegram_ingress import PocketDecision, is_pocket_confirmation
from eva.contracts.base import JsonValue
from eva.operations.appliance_pocket_pairing import CurrentOwnerPocketPairings, OwnerPocketRecord


_CHALLENGE_TTL = timedelta(minutes=5)
_APPROVAL_TTL = timedelta(days=30)
_ISSUE_COOLDOWN = timedelta(minutes=1)
_MAX_WRONG_CODES = 3
_PAIRED_GRANT_RE = re.compile(r"aps_([a-f0-9]{32})")
_CODE_RE = re.compile(r"[A-Za-z0-9_-]{38}")
_VALID_COMMAND_RE = re.compile(r"/?(?i:pocket)[ ]+((?i:ja|nee))[ ]+([A-Za-z0-9_-]{38})")
_DIGEST_RE = re.compile(r"[a-f0-9]{64}")


class PocketDeviceApprovalError(ValueError):
    """No current authority, or a request that cannot safely change it."""


@dataclass(frozen=True, slots=True)
class PocketPairing:
    """Server-derived UUIDs; pairing_id is a surrogate and never a cookie value."""

    device_id: UUID
    pairing_id: UUID
    expires_at: datetime

    @classmethod
    def from_owner_pocket_record(
        cls, *, grant_id: str, form_factor: str, expires_at_epoch: int,
    ) -> PocketPairing:
        """Adapt the exact server-issued grant after resolving the real cookie.

        This does not read or authenticate cookies and is not a public-ID lookup.
        Grant IDs rotate on re-pair, so a single opaque UUID serves both roles.
        """
        match = _PAIRED_GRANT_RE.fullmatch(grant_id) if isinstance(grant_id, str) else None
        if form_factor != "owner_pocket" or match is None:
            raise PocketDeviceApprovalError("Expected a concrete owner Pocket grant")
        grant = UUID(hex=match[1])
        if type(expires_at_epoch) is not int:
            raise PocketDeviceApprovalError("Invalid owner Pocket pairing deadline")
        try:
            expires_at = datetime.fromtimestamp(expires_at_epoch, UTC)
        except (OverflowError, OSError, TypeError, ValueError) as exc:
            raise PocketDeviceApprovalError("Invalid owner Pocket pairing deadline") from exc
        return cls(grant, grant, expires_at)


@dataclass(frozen=True, slots=True)
class PocketChallenge:
    code: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PocketPrivateDeviceGrant:
    """Marker for a specific current pairing; does not itself authorize any tool."""

    device_id: UUID
    pairing_digest: str
    owner_binding_digest: str
    expires_at: datetime


PairingLoader = Callable[[UUID], PocketPairing | None]
TelegramOwnerVerifier = Callable[[ConversationTurn, int, str], UUID | None]


def current_appliance_pocket_pairing_loader(records: CurrentOwnerPocketPairings) -> PairingLoader:
    """Use only the Wizard's current persisted records as Core pairing authority."""

    def load(device_id: UUID) -> PocketPairing | None:
        record = records.for_device(device_id)
        if record is None:
            return None
        return PocketPairing.from_owner_pocket_record(
            grant_id=record.grant_id, form_factor="owner_pocket",
            expires_at_epoch=record.expires_at_epoch,
        )

    return load


def _digest(kind: str, value: str) -> str:
    return sha256(f"eva-pocket-private-device:v1:{kind}:{value}".encode("ascii")).hexdigest()


def _token(device: UUID) -> str:
    return base64.urlsafe_b64encode(device.bytes + secrets.token_bytes(12)).decode("ascii").rstrip("=")


def _device_from_code(code: str) -> UUID:
    if _CODE_RE.fullmatch(code) is None:
        raise PocketDeviceApprovalError("Invalid Pocket confirmation")
    raw = base64.urlsafe_b64decode(code + "==")
    if len(raw) != 28 or base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != code:
        raise PocketDeviceApprovalError("Invalid Pocket confirmation")
    return UUID(bytes=raw[:16])


class PocketDeviceApproval:
    """Durable one-confirmation grant over the installation's existing timeline.

    load_pairing returns only a still-live owner Pocket record for this installation,
    never a general pair-session lookup. current_owner_binding independently
    revalidates the configured owner's canonical authorization. verify_telegram_owner
    must use trusted connector metadata and the live private Telegram allowlist.
    Only a trusted host endpoint may construct the proof passed to begin or revoke.
    """

    def __init__(
        self, engine: Engine, *, tenant_id: str, installation_id: str,
        load_pairing: PairingLoader, current_owner_binding: Callable[[], UUID | None],
        verify_telegram_owner: TelegramOwnerVerifier,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.tenant_id = tenant_id
        self.installation_id = installation_id
        self.timeline = PostgresOperationalTimeline(
            engine, external_timeline_scope(tenant_id, installation_id, "Pocket scope required"),
        )
        self._load_pairing = load_pairing
        self._owner_binding = current_owner_binding
        self._verify_telegram_owner = verify_telegram_owner
        self._clock = clock

    def _now(self) -> datetime:
        current = self._clock()
        if current.tzinfo is None or current.utcoffset() is None:
            raise PocketDeviceApprovalError("Pocket confirmation clock is not UTC-aware")
        return current.astimezone(UTC).replace(microsecond=0)

    @staticmethod
    def _thread(device_id: UUID) -> str:
        return "pocket-private-device:" + _digest("device-id", device_id.hex)

    @staticmethod
    def _pair_digest(pairing: PocketPairing) -> str:
        return _digest("pairing", f"{pairing.device_id.hex}:{pairing.pairing_id.hex}")

    def _current_owner(self) -> UUID:
        owner = self._owner_binding()
        if not isinstance(owner, UUID):
            raise PocketDeviceApprovalError("Private Pocket owner authority unavailable")
        return owner

    def _require_pairing(self, pairing: PocketPairing) -> None:
        if (not isinstance(pairing, PocketPairing)
                or self._load_pairing(pairing.device_id) != pairing
                or self._now() >= pairing.expires_at):
            raise PocketDeviceApprovalError("Private Pocket pairing is not current")

    def _read(self, device: UUID) -> tuple[CheckpointState, dict[str, JsonValue]] | None:
        try:
            state, events = self.timeline.load_with_events(self._thread(device))
        except TimelineNotFound:
            return None
        values = events[-1].payload.get("data") if events else None
        if not isinstance(values, dict):
            raise PocketDeviceApprovalError("Private Pocket authority record is invalid")
        expected = {"pairing_sha256", "owner_binding_sha256"}
        if state.phase in {"pending", "blocked"}:
            expected.add("code_sha256")
        if (state.phase not in {"pending", "blocked", "approved", "denied", "revoked"}
                or values.keys() != expected
                or any(not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None
                       for value in values.values())):
            raise PocketDeviceApprovalError("Private Pocket authority record is invalid")
        return state, values

    def _advance(
        self, pairing: PocketPairing, state: CheckpointState, *,
        phase: Literal["pending", "blocked", "approved", "denied", "revoked"],
        occurred_at: datetime, data: dict[str, JsonValue], deadline: datetime | None,
        retries: int = 0, unexpired: bool = False,
    ) -> None:
        self.timeline.transition(
            thread_id=self._thread(pairing.device_id),
            expected_revision=state.revision,
            checkpoint_id=f"{state.thread_id}:{state.revision + 1}",
            phase=phase, status="active" if phase in {"pending", "blocked", "approved"} else "completed",
            event_type=f"POCKET_PRIVATE_DEVICE_{phase.upper()}",
            occurred_at=occurred_at, data=data, deadline=deadline, retry_count=retries,
            require_unexpired=unexpired,
        )

    def begin(self, pairing: PocketPairing) -> PocketChallenge:
        """Explicit browser initiation; code is returned once and never persisted."""
        self._require_pairing(pairing)
        now = self._now()
        deadline = min(now + _CHALLENGE_TTL, pairing.expires_at)
        owner = self._current_owner()
        binding = {
            "pairing_sha256": self._pair_digest(pairing),
            "owner_binding_sha256": _digest("owner-binding", owner.hex),
        }
        existing = self._read(pairing.device_id)
        code = _token(pairing.device_id)
        data: dict[str, JsonValue] = {**binding, "code_sha256": _digest("code", code)}
        try:
            if existing is None:
                thread = self._thread(pairing.device_id)
                self.timeline.create_thread(
                    thread_id=thread, checkpoint_id=f"{thread}:1", occurred_at=now,
                    data=data, event_type="POCKET_PRIVATE_DEVICE_PENDING",
                    phase="pending", deadline=deadline,
                )
            else:
                state, values = existing
                if state.deadline is not None and now < state.deadline:
                    if state.phase in {"pending", "blocked"} and values["pairing_sha256"] == binding["pairing_sha256"]:
                        raise PocketDeviceApprovalError("A Pocket challenge already exists")
                    if state.phase == "approved" and all(values[k] == v for k, v in binding.items()):
                        raise PocketDeviceApprovalError("This Pocket device is already approved")
                if now < state.updated_at + _ISSUE_COOLDOWN:
                    raise PocketDeviceApprovalError("Wait before starting another Pocket challenge")
                self._advance(
                    pairing, state, phase="pending", occurred_at=now, data=data, deadline=deadline,
                )
        except CheckpointConflict as exc:
            raise PocketDeviceApprovalError("Pocket challenge state changed") from exc
        return PocketChallenge(code, deadline)

    def confirm_message(
        self, turn: ConversationTurn, *, telegram_user_id: int, chat_id: str,
    ) -> PocketDecision | None:
        """Return None only for unrelated chat. Consume even a rejected command."""
        text = turn.text.strip()
        if not is_pocket_confirmation(text):
            return None
        command = _VALID_COMMAND_RE.fullmatch(text)
        if command is None:
            return "invalid"
        private_chat = f"telegram:{telegram_user_id}"
        if (type(telegram_user_id) is not int or telegram_user_id <= 0 or chat_id != str(telegram_user_id)
                or turn.tenant_id != self.tenant_id or turn.installation_id != self.installation_id
                or turn.conversation_id != private_chat
                or turn.audience.kind != "private_person"
                or turn.audience.principal_id != turn.principal_id):
            return "invalid"
        try:
            owner = self._current_owner()
            if self._verify_telegram_owner(turn, telegram_user_id, chat_id) != owner:
                return "invalid"
            code = command[2]
            device = _device_from_code(code)
            pairing = self._load_pairing(device)
            if pairing is None or pairing.device_id != device:
                return "invalid"
            self._require_pairing(pairing)
            loaded = self._read(device)
            if loaded is None:
                return "invalid"
            state, values = loaded
            now = self._now()
            owner_digest = _digest("owner-binding", owner.hex)
            pairing_digest = self._pair_digest(pairing)
            if (state.phase != "pending" or state.deadline is None or now >= state.deadline
                    or values["pairing_sha256"] != pairing_digest
                    or values["owner_binding_sha256"] != owner_digest):
                return "invalid"
            expected = values.get("code_sha256")
            if not isinstance(expected, str) or not hmac.compare_digest(expected, _digest("code", code)):
                attempts = min(state.retry_count + 1, _MAX_WRONG_CODES)
                self._advance(
                    pairing, state, phase="blocked" if attempts == _MAX_WRONG_CODES else "pending",
                    occurred_at=now, data=values, deadline=state.deadline,
                    retries=attempts, unexpired=True,
                )
                return "invalid"
            # Check both authorities again immediately before the conditional commit.
            self._require_pairing(pairing)
            if self._current_owner() != owner or self._verify_telegram_owner(turn, telegram_user_id, chat_id) != owner:
                return "invalid"
            accepted = command[1].casefold() == "ja"
            self._advance(
                pairing, state, phase="approved" if accepted else "denied", occurred_at=now,
                data={"pairing_sha256": pairing_digest, "owner_binding_sha256": owner_digest},
                deadline=min(now + _APPROVAL_TTL, pairing.expires_at) if accepted else None,
                unexpired=True,
            )
            return "approved" if accepted else "denied"
        except (CheckpointConflict, PocketDeviceApprovalError):
            return "invalid"

    def revoke(self, pairing: PocketPairing) -> bool:
        """Trusted unpair hook; use the removed pairing surrogate, not a browser ID.

        Removing or rotating the real pairing already fails every current-grant
        recheck. This persists revocation for exactly the removed generation even
        if it raced with a confirmation.
        """
        pairing_digest = self._pair_digest(pairing)
        for _ in range(3):
            current = self._read(pairing.device_id)
            if current is None:
                return False
            state, data = current
            if (state.phase in {"revoked", "denied"}
                    or data["pairing_sha256"] != pairing_digest):
                return False
            try:
                self._advance(
                    pairing, state, phase="revoked", occurred_at=self._now(),
                    data={"pairing_sha256": pairing_digest,
                          "owner_binding_sha256": data["owner_binding_sha256"]},
                    deadline=None,
                )
                return True
            except CheckpointConflict:
                continue
        raise PocketDeviceApprovalError("Pocket revocation still has concurrent changes")

    def require_current(self, pairing: PocketPairing) -> PocketPrivateDeviceGrant:
        """Re-read an exact, unexpired grant and both live host authorities."""
        self._require_pairing(pairing)
        owner = self._current_owner()
        current = self._read(pairing.device_id)
        if current is None:
            raise PocketDeviceApprovalError("Private Pocket device is not approved")
        state, values = current
        pairing_digest = self._pair_digest(pairing)
        owner_digest = _digest("owner-binding", owner.hex)
        if (state.phase != "approved" or state.deadline is None or self._now() >= state.deadline
                or values["pairing_sha256"] != pairing_digest or values["owner_binding_sha256"] != owner_digest):
            raise PocketDeviceApprovalError("Private Pocket device approval is not current")
        self._require_pairing(pairing)
        if self._current_owner() != owner:
            raise PocketDeviceApprovalError("Private Pocket owner authority changed")
        return PocketPrivateDeviceGrant(
            pairing.device_id, pairing_digest, owner_digest,
            min(state.deadline, pairing.expires_at),
        )


class BrowserPocketApproval:
    """Resolve the actual cookie afresh, never a browser-provided device ID."""

    def __init__(self, records: CurrentOwnerPocketPairings, approval: PocketDeviceApproval) -> None:
        self._records = records
        self._approval = approval

    @staticmethod
    def _pairing(record: OwnerPocketRecord | None) -> PocketPairing:
        if record is None:
            raise PocketBrowserRejected("re_pair", 403)
        try:
            return PocketPairing.from_owner_pocket_record(
                grant_id=record.grant_id, form_factor="owner_pocket", expires_at_epoch=record.expires_at_epoch,
            )
        except PocketDeviceApprovalError as error:
            raise PocketBrowserRejected("unavailable", 503) from error

    def _check(self, pairing: PocketPairing) -> UUID:
        try:
            self._approval._require_pairing(pairing)
        except PocketDeviceApprovalError as error:
            raise PocketBrowserRejected("re_pair", 403) from error
        try:
            return self._approval._current_owner()
        except (SQLAlchemyError, PocketDeviceApprovalError) as error:
            raise PocketBrowserRejected("unavailable", 503) from error

    def current_voice_device(self, cookie: str) -> UUID | None:
        """Server-only check; this never serializes a grant into the browser."""
        try:
            pairing = self._pairing(self._records.for_browser(cookie))
            return self._approval.require_current(pairing).device_id
        except (SQLAlchemyError, PocketBrowserRejected, PocketDeviceApprovalError):
            return None

    def status(self, cookie: str | None) -> dict[str, JsonValue]:
        return self._status(self._pairing(self._records.for_browser(cookie)))

    def _status(self, pairing: PocketPairing) -> dict[str, JsonValue]:
        try:
            owner = self._check(pairing)
            current = self._approval._read(pairing.device_id)
            if self._check(pairing) != owner:
                raise PocketBrowserRejected("unavailable", 503)
            if current is None:
                return {"state": "needs_confirmation"}
            state, values = current
            if (state.deadline is None or self._approval._now() >= state.deadline
                    or values["pairing_sha256"] != self._approval._pair_digest(pairing)
                    or values["owner_binding_sha256"] != _digest("owner-binding", owner.hex)):
                return {"state": "needs_confirmation"}
            if state.phase == "approved":
                grant = self._approval.require_current(pairing)
                return {"state": "approved", "expires_at": grant.expires_at.isoformat()}
            if state.phase in {"pending", "blocked"}:
                return {"state": state.phase, "expires_at": min(state.deadline, pairing.expires_at).isoformat()}
            return {"state": "needs_confirmation"}
        except (SQLAlchemyError, PocketDeviceApprovalError) as error:
            raise PocketBrowserRejected("unavailable", 503) from error

    def begin(self, cookie: str | None) -> dict[str, JsonValue]:
        return self._begin(self._pairing(self._records.for_browser(cookie)))

    def _begin(self, pairing: PocketPairing) -> dict[str, JsonValue]:
        try:
            owner = self._check(pairing)
            challenge = self._approval.begin(pairing)
            if self._check(pairing) != owner:
                raise PocketBrowserRejected("unavailable", 503)
        except PocketDeviceApprovalError as error:
            # Expected contention or an existing approval; never expose storage details.
            self._check(pairing)
            raise PocketBrowserRejected("conflict", 409) from error
        except SQLAlchemyError as error:
            raise PocketBrowserRejected("unavailable", 503) from error
        return {"state": "pending", "code": challenge.code, "expires_at": challenge.expires_at.isoformat()}

    def dispatch_from_wizard(self, operation: str, device: UUID) -> dict[str, JsonValue]:
        """Accept only Core's private host socket and reload the exact live pairing."""
        pairing = self._pairing(self._records.for_device(device))
        if operation == "status":
            return self._status(pairing)
        if operation == "begin":
            return self._begin(pairing)
        if operation == "voice":
            try:
                return {"approved": self._approval.require_current(pairing).device_id == device}
            except (SQLAlchemyError, PocketDeviceApprovalError):
                return {"approved": False}
        raise PocketBrowserRejected("unavailable", 503)
