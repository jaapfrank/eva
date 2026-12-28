"""Integrity checks and execution ownership for the private automation ledger."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re

from eva.operations.installer_safety import owner_only_lock
from eva.operations.mcp_plugins.common import read_private_json


class InvalidScheduleStore(ValueError):
    """An existing schedule cannot be safely read or changed."""


class ExecutionUnavailable(RuntimeError):
    """Another hub owns this automation or the lock could not be secured."""


def execution_lock(path: Path, aid: str):
    # The OS releases this lock after process death. A durable run_id alone
    # cannot distinguish a crashed worker from one still running yesterday's job.
    return owner_only_lock(
        path.with_name(f".{path.name}.{aid}.run.lock"), blocking=False, error=ExecutionUnavailable,
        unavailable_message=f"Automatisering '{aid}' is al bezig of kan niet veilig starten.",
    )


def _valid_schedule(row: dict) -> bool:
    times = row.get("dagelijks_om")
    step = row.get("interval_minuten")
    if (type(row.get("enabled")) is not bool or type(step) is not int
            or step != 0 and not 5 <= step <= 1440
            or not isinstance(times, list) or len(times) > 6 or not (times or step)
            or any(not isinstance(t, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t)
                   for t in times)):
        return False
    try:
        for key in ("last_run_at", "updated_at"):
            stamp = row.get(key, "")
            if stamp != "" and datetime.fromisoformat(stamp).tzinfo is None:
                return False
        slot = row.get("last_run_slot", "")
        if slot != "":
            datetime.strptime(slot, "%Y-%m-%dT%H:%M")
    except (ValueError, TypeError, OverflowError):
        return False
    return True


def load_schedules(path: Path) -> list[dict]:
    if not path.exists() and not path.is_symlink():
        return []
    raw = read_private_json(path, {})
    rows = raw.get("automations")
    if (raw.get("contract") != "EvaScheduledAutomations/v1"
            or not isinstance(rows, list) or len(rows) > 24
            or any(not isinstance(row, dict) or not _valid_schedule(row) or not isinstance(row.get("automation_id"), str)
                   or not re.fullmatch(r"[a-z0-9_-]{1,48}", row["automation_id"]) for row in rows)
            or len({row["automation_id"] for row in rows}) != len(rows)):
        raise InvalidScheduleStore("De bestaande planning is onleesbaar of ongeldig. Controleer het bestand.")
    return rows


def update_plan(items, plan):
    """Replays leave even paused or in-flight plans untouched. Edits keep consumed slots."""
    previous = next((i for i in items if i["automation_id"] == plan["automation_id"]), None)
    if previous is not None:
        if all(previous.get(k) == v for k, v in plan.items()):
            return previous
        items.remove(previous)
    elif len(items) >= 24:
        raise InvalidScheduleStore("Er staan al 24 automatiseringen. Verwijder er eerst één.")
    old = previous or {}
    plan.update(enabled=old.get("enabled", True), last_run_at=old.get("last_run_at", ""), last_run_slot=old.get("last_run_slot", ""),
                last_ok=None, last_summary="")
    items.insert(0, plan)
    return None
