"""Fase 5A & 5B (P1-05 / F2.1) — Privacy-Preserving Household Observation & 7-Day Stability Ledger.

Tracks real installed household usage for Jaap and Lola across one contiguous release window
without storing conversation text, media bytes, network addresses, or credentials.

Invariants:
- Household scope is strictly Jaap (`owner-jaap`) and Lola (`family-lola`).
- Release changes archive the previous window and restart the contiguous 7-day (`168h`) clock
  required by `F2.1` ("Zeven aaneengesloten dagen op één stabiele release").
- Unknown or subscription-backed model costs remain `None` (`AGENTS.md`: never invent costs
  or claim household acceptance prematurely).
- Persistent state uses `0o700` directory + `0o600` atomic file replacement under `fcntl.flock`.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path

from eva.data_paths import configured_data_dir
import re
import secrets
import threading
from typing import Any, Iterator, TYPE_CHECKING

from eva.application.household_head_settings import _iso, _parse_iso_offset as _parse_iso, _utc_now  # noqa: F401 - native summary
from eva.application.task_runtime import engine

if TYPE_CHECKING:
    from eva.application.conversation import ConversationModelUsage

_SAFE_RELEASE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
MAX_DAILY_BUCKETS = 30
MAX_PRIOR_WINDOWS = 16
SEVEN_DAYS_HOURS = 168.0
REQUIRED_ACTIVE_DAYS = 7


def _normalize_release_id(raw: str | None) -> str:
    candidate = (raw or "").strip()
    if not candidate:
        candidate = os.environ.get("EVA_RELEASE_ID", "").strip() or "installed-local-release"
    if not _SAFE_RELEASE_RE.fullmatch(candidate):
        cleaned = re.sub(r"[^A-Za-z0-9_.:-]+", "-", candidate).strip("-")[:96]
        return cleaned or "installed-local-release"
    return candidate


def household_day_used(day: str, bucket: Any) -> bool:
    """One dated, internally consistent household turn. Idle work alone is not use."""
    return bool(engine().household_day_turns(day, bucket))


def observation_file(runtime_root: Path | None = None) -> Path:
    configured = os.environ.get("EVA_HOUSEHOLD_OBSERVATION_FILE", "").strip()
    if configured:
        return Path(configured)
    if (isolated := configured_data_dir()) is not None:
        return isolated / "work" / "household-observation" / "ledger-v1.json"
    if runtime_root is not None:
        return runtime_root / "work" / "household-observation" / "ledger-v1.json"
    for candidate in (
        Path("/var/lib/eva/work/household-observation/ledger-v1.json"),
        Path("/tmp/eva-household-observation/ledger-v1.json"),
    ):
        try:
            candidate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.access(candidate.parent, os.W_OK):
                return candidate
        except OSError:
            continue
    return Path("/tmp/eva-household-observation/ledger-v1.json")


class HouseholdObservationLedger:
    """Durable, privacy-safe household observation and 7-day release stability tracker."""

    def __init__(
        self,
        *,
        state_file: Path | None = None,
        release_id: str | None = None,
        runtime_metrics_probe: Callable[[], dict[str, Any]] | None = None,
        now: datetime | None = None,
    ) -> None:
        raw_target = state_file or observation_file()
        if raw_target.is_symlink() or raw_target.parent.is_symlink():
            raise OSError("HouseholdObservationLedger refuses symlinked state path")
        self._state_file = raw_target.parent.resolve() / raw_target.name
        self._lock_file = self._state_file.with_suffix(".lock")
        if self._state_file.is_symlink() or self._lock_file.is_symlink():
            raise OSError("HouseholdObservationLedger refuses symlinked state or lock file")
        self._release_id = _normalize_release_id(release_id)
        self._runtime_metrics_probe = runtime_metrics_probe
        self._mem_lock = threading.Lock()
        self._ensure_release_window(now=now)

    @contextmanager
    def _locked_state(
        self, *, write: bool, now: datetime | None = None, opening: bool = False
    ) -> Iterator[dict[str, Any]]:
        current = _utc_now(now)
        if self._state_file.parent.is_symlink():
            raise OSError("HouseholdObservationLedger refuses symlinked state directory")
        self._state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self._state_file.parent, 0o700)
        except OSError:
            pass
        if self._state_file.is_symlink() or self._lock_file.is_symlink():
            raise OSError("HouseholdObservationLedger refuses symlinked state or lock file")
        with self._mem_lock:
            lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(self._lock_file), lock_flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                state = self._read_or_default(current)
                # Only startup may rotate the window. An old process can still be draining.
                if opening and write:
                    self._reconcile_release_in_place(state, current)
                elif state.get("current_release_id") != self._release_id:
                    raise RuntimeError("Household observation release changed")
                yield state
                if write:
                    self._write_atomic(state)
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _ensure_release_window(self, *, now: datetime | None = None) -> None:
        with self._locked_state(write=True, now=now, opening=True):
            pass

    def _read_or_default(self, current: datetime) -> dict[str, Any]:
        if self._state_file.is_symlink():
            raise OSError("HouseholdObservationLedger refuses symlinked state file")
        if self._state_file.exists():
            read_fd = os.open(
                str(self._state_file), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                with os.fdopen(read_fd, "r", encoding="utf-8") as handle:
                    raw_text = handle.read()
                loaded = json.loads(raw_text)
                if isinstance(loaded, dict) and loaded.get("contract") == "EvaHouseholdObservationLedger/v1":
                    return loaded
            except json.JSONDecodeError:
                pass
        return {
            "contract": "EvaHouseholdObservationLedger/v1",
            "current_release_id": self._release_id,
            "release_started_at": _iso(current),
            "unresolved_critical_errors": 0,
            "owner_acceptance": {
                "accepted": False,
                "accepted_at": None,
                "accepted_release_id": None,
                "note": None,
            },
            "daily_buckets": {},
            "prior_release_windows": [],
        }

    def _reconcile_release_in_place(self, state: dict[str, Any], current: datetime) -> None:
        engine().household_rollover(state, current, self._release_id, MAX_PRIOR_WINDOWS)

    def _write_atomic(self, state: dict[str, Any]) -> None:
        buckets = state.get("daily_buckets")
        if isinstance(buckets, dict) and len(buckets) > MAX_DAILY_BUCKETS:
            keep_keys = sorted(buckets.keys())[-MAX_DAILY_BUCKETS:]
            state["daily_buckets"] = {k: buckets[k] for k in keep_keys}
        tmp_path = self._state_file.with_name(f"{self._state_file.name}.{secrets.token_hex(8)}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp_path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            if self._state_file.is_symlink():
                raise OSError("HouseholdObservationLedger refuses symlinked state file")
            os.replace(tmp_path, self._state_file)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def _record(self, now, kind, *args):
        current = _utc_now(now)
        with self._locked_state(write=True, now=current) as state:
            engine().household_record(state, current.date().isoformat(), kind, args)

    def record_turn(
        self,
        *,
        principal_id: str | None,
        channel: str,
        used_model: bool | None = True,
        model_usage: ConversationModelUsage | None = None,
        elapsed_ms: float | None = None,
        known_cost_eur: float | None = None,
        now: datetime | None = None,
    ) -> None:
        self._record(now, "turn", principal_id, channel, elapsed_ms, model_usage, used_model, known_cost_eur)

    def record_zero_token_idle_tick(self, *, count: int = 1, now: datetime | None = None) -> None:
        if count > 0:
            self._record(now, "idle", int(count))

    def record_reflex_hit(self, *, latency_ms: float, now: datetime | None = None) -> None:
        self._record(now, "reflex", float(latency_ms))

    def record_proactive_decision(self, *, accepted: bool, now: datetime | None = None) -> None:
        self._record(now, "decision", accepted)

    def record_runtime_fault(
        self, *, critical: bool = False, repaired: bool = False, now: datetime | None = None
    ) -> None:
        self._record(now, "error", critical, repaired)

    def record_self_repair_verified(self, *, resolved_critical: bool = True, now: datetime | None = None) -> None:
        self._record(now, "repair", resolved_critical)

    def record_owner_acceptance(self, *, note: str, now: datetime | None = None) -> dict[str, Any]:
        cleaned_note = re.sub(r"\s+", " ", str(note or "")).strip()[:280]
        if not cleaned_note:
            raise ValueError("Owner acceptance requires a short confirmation note")
        current = _utc_now(now)
        with self._locked_state(write=True, now=current) as state:
            summary = self._build_summary(state, current, include_external_probe=False)
            if not summary["release_window"]["seven_day_gate_met"]:
                raise ValueError(
                    "F2.2 owner acceptance is refused until 7 contiguous days of stable household usage (F2.1) are complete"
                )
            state["owner_acceptance"] = {
                "accepted": True,
                "accepted_at": _iso(current),
                "accepted_release_id": state["current_release_id"],
                "note": cleaned_note,
            }
            return self._build_summary(state, current, include_external_probe=False)

    def snapshot(
        self,
        *,
        now: datetime | None = None,
        include_external_probe: bool = True,
    ) -> dict[str, Any]:
        current = _utc_now(now)
        # Each read already decodes an isolated document. Avoid a second JSON round trip.
        with self._locked_state(write=False, now=current) as state:
            snapshot = state
        return self._build_summary(snapshot, current, include_external_probe=include_external_probe)

    def _build_summary(
        self,
        state: dict[str, Any],
        current: datetime,
        *,
        include_external_probe: bool,
    ) -> dict[str, Any]:
        summary = engine().household_metrics(
            state, current, self._release_id, SEVEN_DAYS_HOURS, REQUIRED_ACTIVE_DAYS)
        live_db_window: dict[str, Any] | None = None
        if include_external_probe and self._runtime_metrics_probe is not None:
            try:
                probed = self._runtime_metrics_probe()
                if isinstance(probed, dict):
                    live_db_window = probed
            except Exception:
                live_db_window = {"state": "unavailable"}

        summary["live_database_window"] = live_db_window
        return summary


__all__ = ["HouseholdObservationLedger", "observation_file"]
