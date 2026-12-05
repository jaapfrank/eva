"""Read the Wizard's current managed Pocket pairings without holding a stale cache."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from uuid import UUID


_MAX_SNAPSHOT_BYTES = 64 * 1024
_SESSION_KEY = re.compile(r"[0-9a-f]{64}")
_GRANT_ID = re.compile(r"aps_([0-9a-f]{32})")


@dataclass(frozen=True, slots=True)
class OwnerPocketRecord:
    """Safe server-side view, with no cookie, cookie hash or device label."""

    grant_id: str
    expires_at_epoch: int


class CurrentOwnerPocketPairings:
    """Wizard remains the only writer; read its atomically replaced file on every check."""

    def __init__(
        self, workspace: Path, *, clock: Callable[[], float] = time.time,
    ) -> None:
        self._file = workspace / "sessions.private.json"
        self._clock = clock

    def _records(self) -> dict[str, OwnerPocketRecord]:
        try:
            with self._file.open("rb") as source:
                raw = source.read(_MAX_SNAPSHOT_BYTES + 1)
            if len(raw) > _MAX_SNAPSHOT_BYTES:
                return {}
            payload = json.loads(raw)
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(payload, dict) or payload.get("contract") != "EvaApplianceSessions/v1":
            return {}
        sessions = payload.get("sessions")
        devices = payload.get("paired_devices")
        if not isinstance(sessions, dict) or not isinstance(devices, dict):
            return {}
        if len(sessions) > 32 or len(devices) > 32:
            return {}
        now = self._clock()
        ids: set[str] = set()
        records: dict[str, OwnerPocketRecord] = {}
        for key, device in devices.items():
            if not isinstance(key, str) or _SESSION_KEY.fullmatch(key) is None or not isinstance(device, dict):
                return {}
            grant = device.get("grant_id")
            form = device.get("form_factor")
            label = device.get("label")
            expiry = sessions.get(key)
            if (
                not isinstance(grant, str) or _GRANT_ID.fullmatch(grant) is None
                or grant in ids
                or form not in ("owner_pocket", "owner_browser")
                or not isinstance(label, str) or not 1 <= len(label) <= 80
                or not isinstance(expiry, int) or isinstance(expiry, bool)
            ):
                return {}
            ids.add(grant)
            if form == "owner_pocket" and now < expiry:
                records[key] = OwnerPocketRecord(grant, expiry)
        return records

    def for_browser(self, session_cookie: str | None) -> OwnerPocketRecord | None:
        """For the Wizard's authenticated request only; never use URL or JSON as proof."""
        if not session_cookie or not 1 <= len(session_cookie) <= 128 or not session_cookie.isascii():
            return None
        return self._records().get(sha256(session_cookie.encode("ascii")).hexdigest())

    def for_device(self, device_id: UUID) -> OwnerPocketRecord | None:
        """Recheck the device bound to a server-issued challenge or a live call."""
        wanted = f"aps_{device_id.hex}"
        return next((record for record in self._records().values() if record.grant_id == wanted), None)
