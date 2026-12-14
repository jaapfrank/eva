"""An admitted person's near-term plans and their last acknowledged reminder."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import hashlib
import json
import logging

from eva.adapters.postgres.heartbeat_claim import latest_outcome
from eva.application.conversation import RecentConversationMessage
from eva.contracts.timestamps import parse_utc_timestamp

_LOG = logging.getLogger(__name__)
REMINDER_ROLE = "Eva via persoonlijke herinnering"


def event_start(row, zone):
    """Preserve provider offsets. Floating times use the calendar's local zone."""
    if row.get("all_day"):
        return None
    raw = row.get("start_iso") or row.get("start") or row.get("start_utc") or row.get("dtstart")
    try:
        if isinstance(raw, datetime):
            when = raw
        elif isinstance(raw, str) and ("T" in raw or " " in raw):
            when = datetime.fromisoformat(raw)
        else:
            return None
        if when.tzinfo is None:
            tz = UTC if raw == row.get("start_utc") else zone
            when = when.replace(tzinfo=tz)
            if (when.utcoffset() != when.replace(fold=1).utcoffset()
                    or when.astimezone(UTC).astimezone(tz) != when):
                return None
        return when.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def local_plans(root, name, local):
    """Read only explicitly shared or unambiguously assigned board dates."""
    path = root / "wall-dashboard-config.json"
    if not path.is_file() or path.is_symlink():
        return []
    raw = json.loads(path.read_bytes())
    members = [m for m in raw.get("members", []) if m.get("id")]
    matches = [m["id"] for m in members if str(m.get("name", "")).strip().casefold() == name.casefold()]
    target = matches[0] if len(matches) == 1 and sum(m["id"] == matches[0] for m in members) == 1 else None
    days = {(local.date() + timedelta(days=n)).isoformat() for n in range(3)}
    result = []
    for item in raw.get("custom_events", []):
        who = item.get("member_id")
        if not who or who not in ("gezin", target) or item.get("date") not in days:
            continue
        label = str(item.get("title") or "").strip()[:100]
        if label:
            result.append({"date": item["date"], "time": "" if item.get("all_day") else
                           str(item.get("start_time") or "")[:5], "title": label,
                           "for": "family" if who == "gezin" else "self"})
    return sorted(result, key=lambda x: (x["date"], x["time"]))[:5]


def delivery_key(token, chat_id):
    """Opaque Telegram callback and receipt key for this exact fire and destination."""
    return "pf_" + hashlib.sha256(f"{token}:{chat_id}".encode()).hexdigest()[:32]


def _receipt(feedback, rows, principal, alias, before, now):
    if feedback is None:
        return None
    authorized = set()
    for row in rows:
        fires = row.match_config.get("_fires", [])
        if (row.principal_id == principal and row.trigger_kind in ("one_shot", "cron", "calendar")
                and row.status in ("active", "completed") and row.last_fired_at is not None
                and fires and latest_outcome(row, now) == "delivered"):
            key = delivery_key(fires[-1]["token"], alias.removeprefix("telegram:"))
            authorized.add((row.tenant_id, row.installation_id, key))
    if not authorized:
        return None
    for note in feedback.list_recent(principal_id=principal, limit=8):
        if (note.principal_id != principal or note.channel != "telegram"
                or note.outcome not in {"pending", "executed", "expired_ignored"} or note.created_at > before
                or not timedelta() <= now - note.created_at <= timedelta(hours=4)):
            continue
        if (note.tenant_id, note.installation_id, note.notification_id) in authorized:
            text = note.body if note.title.lower() in note.body.lower() else note.title + "\n" + note.body
            return RecentConversationMessage(REMINDER_ROLE, text[:600],
                note.created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return None


def add_personal_day(runtime, member, turn, recent, facts, local):
    """No provider polling, no scheduling, no transfer of one member's chats to another."""
    root, principal, name, alias, _ = member
    try:
        plans = local_plans(root, name, local)
        if plans:
            facts["board_dates"] = plans
    except Exception as exc:
        _LOG.debug("Local agenda unavailable: %s", type(exc).__name__)
    clock = getattr(runtime, "heartbeat", None)
    if clock is None:
        return recent
    try:
        now = local.astimezone(UTC)
        before = min(now, parse_utc_timestamp(turn.occurred_at))
        rows = [r for r in clock.store.list_triggers(principal_id=principal)
                if r.principal_id == principal and r.execution_mode == "deterministic"
                and r.created_at <= before]
        future = sorted((r for r in rows if r.trigger_kind in ("one_shot", "cron")
                        and r.status == "active" and r.fire_at and now < r.fire_at <= now + timedelta(days=2)),
                        key=lambda r: r.fire_at)
        if future:
            facts["planned_reminders"] = [
                {"time": r.fire_at.astimezone(local.tzinfo).isoformat(),
                 "text": str(r.action_payload.get("message") or r.name)[:180]} for r in future[:4]]
        note = _receipt(getattr(clock, "private_feedback", None), rows, principal, alias, before, now)
        if note and not any(m.occurred_at == note.occurred_at and m.text == note.text for m in recent):
            return tuple(sorted((*recent, note), key=lambda m: m.occurred_at))
    except Exception as exc:
        _LOG.debug("Personal reminders unavailable: %s", type(exc).__name__)
    return recent
