"""Canonical status-only fields for the transitional task ledger."""

from __future__ import annotations

from datetime import UTC, datetime
import re
from typing import Any, Mapping


# No conversation, labels, arguments, or provider results belong in this file.
def task_status_record(item: Mapping[str, Any], now_ms: int) -> dict[str, Any]:
    def timestamp(value: object, default: int) -> int:
        return value if type(value) is int and 0 < value <= now_ms else default

    started = timestamp(item.get("started_epoch_ms"), now_ms)
    if "started_epoch_ms" not in item and isinstance(item.get("started_at"), str):
        try:
            legacy = datetime.fromisoformat(item["started_at"])
            if legacy.tzinfo is not None:
                started = timestamp(int(legacy.timestamp() * 1000), started)
        except (ValueError, OverflowError, OSError):
            pass
    updated = timestamp(item.get("updated_epoch_ms"), started)
    status = item.get("status")
    if status not in ("running", "completed", "failed"):
        status = "unknown"
    steps = []
    raw_steps = item.get("steps")
    if isinstance(raw_steps, list):
        for row in raw_steps[-16:]:
            if not isinstance(row, dict):
                continue
            state = row.get("state")
            step: dict[str, Any] = {"state": state if state in ("running", "done", "failed") else "unknown"}
            step_id = row.get("step_id")
            if isinstance(step_id, str) and re.fullmatch(r"stp_[0-9]{10,14}_[0-9a-f]{6,32}", step_id):
                step["step_id"] = step_id
            steps.append(step)
    return {
        "task_id": item["task_id"], "status": status, "started_epoch_ms": started,
        "updated_epoch_ms": updated, "updated_at": datetime.fromtimestamp(updated / 1000, UTC).isoformat(),
        "duration_s": round(max(0, updated - started) / 1000, 1) if status != "running" else None,
        "steps": steps,
    }
