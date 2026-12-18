"""Private per-occurrence ledger for existing household trigger rows.

Only a claim can be reclaimed. Both executing and executed may already have
caused external work, so a crash there must never lead to a blind retry.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from eva.adapters.postgres.household_triggers import HouseholdTrigger


CLAIM_TIMEOUT = timedelta(minutes=2)
_TRANSITIONS = {
    "claimed": {"executing", "unavailable"},
    "executing": {"executed", "failed"},
    "executed": {"delivered", "suppressed", "uncertain", "unavailable"},
}


def _history(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return list(cfg.get("_fires") or ())


def spent_once(trigger: HouseholdTrigger) -> bool:
    history = _history(trigger.match_config)
    if history:
        if trigger.match_config.get("_postponed_after") == history[-1]["token"] and trigger.fire_at:
            return False
        return bool(history[-1]["single"])
    return bool(trigger.fire_count and (
        trigger.trigger_kind == "one_shot"
        or trigger.match_config.get("one_shot_on_fire", trigger.trigger_kind == "arrival")
    ))


def latest_outcome(trigger: HouseholdTrigger, now: datetime) -> str | None:
    history = _history(trigger.match_config)
    if not history:
        return "uncertain" if trigger.fire_count else None
    state = str(history[-1]["state"])
    if trigger.last_fired_at and trigger.last_fired_at <= now - CLAIM_TIMEOUT:
        if state in ("executing", "executed"):
            return "uncertain"
        if state == "claimed" and trigger.trigger_kind not in ("cron", "one_shot"):
            # No durable event body. Don't reconstruct private data after a restart.
            return "uncertain"
    return state


def can_reclaim(trigger: HouseholdTrigger, now: datetime) -> bool:
    return (
        trigger.status in ("active", "paused")
        and trigger.last_fired_at is not None
        and trigger.last_fired_at <= now - CLAIM_TIMEOUT
        and latest_outcome(trigger, now) == "claimed"
    )


def reserve(cfg: dict[str, Any], single: bool, *, reclaim: bool = False) -> dict[str, Any]:
    history = _history(cfg)
    if reclaim:
        history.pop()
    history.append({"token": uuid4().hex, "state": "claimed", "single": single})
    return {**cfg, "_fires": history[-32:]}


def cancel_pending(cfg: dict[str, Any]) -> dict[str, Any]:
    # Explicit pause invalidates pending workers even if immediately resumed.
    return {**cfg, "_fires": [
        {**entry, "state": "cancelled"} if entry["state"] in ("claimed", "executing") else entry
        for entry in _history(cfg)
    ]}


def transition(
    current: HouseholdTrigger, claim: HouseholdTrigger, expected: str, outcome: str, now: datetime
) -> dict[str, Any] | None:
    if outcome not in _TRANSITIONS.get(expected, set()):
        raise ValueError("Invalid heartbeat transition")
    if (current.tenant_id, current.installation_id, current.principal_id) != (
        claim.tenant_id, claim.installation_id, claim.principal_id
    ):
        return None
    source = _history(claim.match_config)
    history = _history(current.match_config)
    for index, entry in enumerate(history):
        if not source or entry["token"] != source[-1]["token"] or entry["state"] != expected:
            continue
        history[index] = {**entry, "state": outcome}
        status = "completed" if entry["single"] and outcome == "delivered" else current.status
        return {"match_config": {**current.match_config, "_fires": history}, "status": status, "updated_at": now}
    return None
