"""Integrity checks and execution ownership for the private automation ledger."""

from __future__ import annotations

from pathlib import Path

from eva.application.task_runtime import engine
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


def load_schedules(path: Path) -> list[dict]:
    if not path.exists() and not path.is_symlink():
        return []
    raw = read_private_json(path, {})
    rows = engine().automation_rows(raw)
    if rows is None:
        raise InvalidScheduleStore("De bestaande planning is onleesbaar of ongeldig. Controleer het bestand.")
    return rows


def update_plan(items, plan):
    """Preserve consumed slots, active claims and existing pause state on replay."""
    try:
        return engine().automation_update(items, plan)
    except ValueError as exc:
        raise InvalidScheduleStore(str(exc)) from exc
