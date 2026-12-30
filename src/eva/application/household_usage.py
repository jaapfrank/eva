"""Bounded household reply metrics. No text, account, model name or per-turn identifiers."""

import json
from pathlib import Path
from typing import Any, TYPE_CHECKING

from eva.application.task_runtime import engine

if TYPE_CHECKING:
    from eva.application.conversation import ConversationModelUsage


def record_usage(bucket: dict[str, Any], release: str, elapsed_ms: float | None,
                 usage: "ConversationModelUsage | None", used_model: bool | None,
                 cost: float | None) -> None:
    engine().household_record_usage(bucket, release, elapsed_ms, usage, used_model, cost)


def complete(bucket: dict[str, Any], release: str) -> bool:
    return engine().household_complete(bucket, release)


def daily_rows(buckets, started, current, turns: dict[str, int | None], release: str) -> list[dict[str, Any]]:
    return engine().household_daily_rows(buckets, started, current, turns, release)


def room_member(state_file: Path, principal: str, conversation: str) -> str | None:
    """Count only a unique server-side membership, never a name or an individual identity."""
    key = engine().household_room_key(principal, conversation)
    if not key or state_file.is_symlink() or not state_file.is_file():
        return None
    return engine().household_room_member(json.loads(state_file.read_bytes()), *key)
