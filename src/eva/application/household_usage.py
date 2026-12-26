"""Bounded household reply metrics. No text, account, model name or per-turn identifiers."""

from datetime import date
import math
import json
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from eva.application.conversation import ConversationModelUsage


def _add(bucket: dict[str, Any], name: str, amount: int = 1) -> None:
    bucket[name] = bucket.get(name, 0) + amount


def record_usage(bucket: dict[str, Any], release: str, elapsed_ms: float | None,
                 usage: "ConversationModelUsage | None", used_model: bool | None,
                 cost: float | None) -> None:
    bucket.setdefault("release_id", release)
    if type(elapsed_ms) in (float, int) and elapsed_ms is not None and 0 <= elapsed_ms <= 86_400_000:
        _add(bucket, "timed_replies")
        _add(bucket, "reply_total_us", round(elapsed_ms * 1000))
    if usage is not None and usage.measurement != "unmeasured":
        attempts = usage.model_attempts or 0
        _add(bucket, "input_tokens", usage.input_tokens or 0)
        _add(bucket, "output_tokens", usage.output_tokens or 0)
        _add(bucket, "partial_replies" if usage.measurement == "partial" else "measured_replies")
    elif usage is None and used_model is False:
        attempts = 0
        _add(bucket, "measured_replies")
        _add(bucket, "input_tokens", 0)
        _add(bucket, "output_tokens", 0)
    else:
        attempts = 0
        _add(bucket, "unknown_replies")
    _add(bucket, "measured_model_calls", attempts)
    if not attempts and not (used_model and usage is None and cost is not None):
        return
    if type(cost) not in (int, float) or cost is None or not math.isfinite(cost) or cost < 0:
        _add(bucket, "unpriced_model_calls", attempts)
    else:
        bucket["known_cost_eur"] = round(bucket.get("known_cost_eur", 0.0) + cost, 6)


def complete(bucket: dict[str, Any], release: str) -> bool:
    """Called after the activity and channel counts have been validated."""
    turns = sum(bucket["channel_turns"].values())
    if not release or bucket.get("release_id") != release or not turns:
        return False
    for key in ("timed_replies", "reply_total_us", "measured_replies", "input_tokens",
                "output_tokens", "measured_model_calls", "unpriced_model_calls"):
        if type(bucket.get(key)) is not int or bucket[key] < 0:
            return False
    return (bucket["timed_replies"] == bucket["measured_replies"] == turns
            and bucket["reply_total_us"] <= turns * 86_400_000_000
            and not bucket.get("partial_replies") and not bucket.get("unknown_replies")
            and bucket["unpriced_model_calls"] <= bucket["measured_model_calls"]
            and (bucket["measured_model_calls"] > 0 or bucket["input_tokens"] == bucket["output_tokens"] == 0))


def daily_rows(buckets, started, current, active: set[str], release: str) -> list[dict[str, Any]]:
    rows = []
    for day in sorted(buckets):
        if not started <= day <= current:
            continue
        try:
            if date.fromisoformat(day).isoformat() != day:
                continue
        except ValueError:
            continue
        b = buckets[day]
        if not isinstance(b, dict):
            continue
        valid = day in active and complete(b, release)
        timed = b.get("timed_replies", 0)
        total = b.get("reply_total_us")
        average = round(total / (1000 * timed), 3) if (
            type(timed) is int and timed > 0 and type(total) is int and 0 <= total <= timed * 86_400_000_000
        ) else None
        cost = b.get("known_cost_eur")
        observed = b.get("measured_replies", 0) + b.get("partial_replies", 0)
        priced = valid and not b.get("unpriced_model_calls") and type(cost) in (int, float)
        rows.append({
            "date": day, "release_id": release if b.get("release_id") == release else None,
            "turns": sum(b["channel_turns"].values()) if day in active else 0,
            "errors": b.get("runtime_errors_detected"), "timed_replies": timed,
            "mean_reply_ms": average, "model_attempts": b.get("measured_model_calls") if observed else None,
            "unknown_replies": b.get("unknown_replies", 0),
            "input_tokens": b.get("input_tokens"), "output_tokens": b.get("output_tokens"),
            "measured_replies": b.get("measured_replies", 0), "partial_replies": b.get("partial_replies", 0),
            "cost_eur": cost if priced and cost is not None and math.isfinite(cost) and cost >= 0 else None,
            "complete": valid,
        })
    return rows


def room_member(state_file: Path, principal: str, conversation: str) -> str | None:
    """Count only a unique server-side membership, never a name or an individual identity."""
    if principal.startswith("household-member:"):
        key, value = "member_id", principal.removeprefix("household-member:")
        if not value or conversation != f"household:member:{value}":
            return None
    elif principal and conversation == f"voice:room:{principal}":
        key, value = "principal_id", principal
    else:
        return None
    if state_file.is_symlink() or not state_file.is_file():
        return None
    # Reading telemetry must never repair a damaged settings file or install default members.
    data = json.loads(state_file.read_bytes())
    if not isinstance(data, dict) or data.get("contract") != "EvaHouseholdHeadState/v1":
        return None
    matches = [m for m in data.get("members", []) if isinstance(m, dict) and m.get(key) == value]
    if (len(matches) == 1 and matches[0].get("role") in {"gezinshoofd", "gezin"}
            and matches[0].get("status") == "active" and matches[0].get("principal_id")):
        return "household-shared"
    return None
