"""An admitted person's near-term plans and their last acknowledged reminder."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import json
import logging

from eva.adapters.postgres.heartbeat_claim import latest_outcome
from eva.adapters.postgres.private_postponement import delivery_key
from eva.application.task_runtime import engine as native_engine
from eva.application.conversation import RecentConversationMessage
from eva.contracts.timestamps import parse_utc_timestamp

_LOG = logging.getLogger(__name__)
_RECEIPT_AGE = timedelta(hours=4)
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


def local_plans(root, name, local, *, upcoming=False, member_id=""):
    """Read only explicitly shared or unambiguously assigned board dates."""
    path = root / "wall-dashboard-config.json"
    if not path.is_file() or path.is_symlink():
        return []
    raw = json.loads(path.read_bytes())
    days = [(local.date() + timedelta(days=n)).isoformat() for n in range(3)]
    return native_engine().household_local_plans(raw, name, days, local, upcoming, member_id)


def _receipt(feedback, rows, principal, alias, before, now):
    if feedback is None or not alias:
        return None
    authorized = set()
    for row in rows:
        fires = row.match_config.get("_fires", [])
        if (row.principal_id == principal and row.trigger_kind in ("one_shot", "cron", "calendar")
                and row.status in ("active", "completed") and row.last_fired_at is not None
                and fires and latest_outcome(row, now) == "delivered"):
            key = delivery_key(fires[-1]["token"], alias.removeprefix("telegram:"))
            authorized.add((row.tenant_id, row.installation_id, key))
            if row.trigger_kind == "one_shot":
                for requested in (True, False):
                    key = delivery_key(fires[-1]["token"], alias.removeprefix("telegram:"), timer=True,
                                       requested=requested)
                    authorized.add((row.tenant_id, row.installation_id, key))
    if not authorized:
        return None
    for note in feedback.list_recent(principal_id=principal, limit=8):
        if (note.principal_id != principal or note.channel != "telegram"
                or note.outcome not in {"pending", "executed", "expired_ignored"} or note.created_at > before
                or not timedelta() <= now - note.created_at <= _RECEIPT_AGE):
            continue
        if (note.tenant_id, note.installation_id, note.notification_id) in authorized:
            text = note.body if note.title.lower() in note.body.lower() else note.title + "\n" + note.body
            return RecentConversationMessage(REMINDER_ROLE, text[:600],
                note.created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return None


def add_personal_day(runtime, member, turn, recent, facts, local):
    """No provider polling, no scheduling, no transfer of one member's chats to another."""
    principal, alias = member[1], member[3]
    clock = getattr(runtime, "heartbeat", None)
    if clock is None:
        return recent
    try:
        now = local.astimezone(UTC)
        before = min(now, parse_utc_timestamp(turn.occurred_at))
        through = now + timedelta(days=2)
        feedback = getattr(clock, "private_feedback", None) if alias else None
        select_day = getattr(type(clock.store), "personal_day_triggers", None)
        candidates = (select_day(clock.store, principal_id=principal, before=before, now=now,
                                 through=through, since=now - _RECEIPT_AGE, feedback=feedback,
                                 chat_id=(alias or "").removeprefix("telegram:"))
                      if select_day else clock.store.list_triggers(principal_id=principal))
        rows = [r for r in candidates
                if r.principal_id == principal and r.execution_mode == "deterministic"
                and r.created_at <= before]
        future = sorted((r for r in rows if r.trigger_kind in ("one_shot", "cron")
                        and r.status == "active" and r.fire_at and now < r.fire_at <= through),
                        key=lambda r: r.fire_at)
        if future:
            facts["planned_reminders"] = [
                {"time": r.fire_at.astimezone(local.tzinfo).isoformat(),
                 "text": str(r.action_payload.get("message") or r.name)[:180]} for r in future[:4]]
        note = _receipt(feedback, rows, principal, alias, before, now)
        if note and not any(m.occurred_at == note.occurred_at and m.text == note.text for m in recent):
            return tuple(sorted((*recent, note), key=lambda m: m.occurred_at))
    except Exception as exc:
        _LOG.debug("Personal reminders unavailable: %s", type(exc).__name__)
    return recent

def postpone_telegram(engine, scope, principal, message, notification_id):
    """Only invoked after the Telegram worker authenticated the sender and chat."""
    from eva.application.cron_schedule import configured_timezone
    import os
    from eva.application.calm_escalation import default_attention_policy
    from eva.application.resident_attention import _inside_quiet_hours
    from eva.adapters.postgres.private_postponement import postpone_timer
    from eva.bootstrap.calm_escalation_runtime import resolve_active_member_telegram_chat_id
    from eva.data_paths import core_model_provider_dir

    clock = datetime.now(UTC)
    zone = configured_timezone()
    policy = default_attention_policy(zone.key)
    active, chat = resolve_active_member_telegram_chat_id(principal,
        settings_dir=core_model_provider_dir(), telegram_bindings_file=os.environ.get("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE"))
    if (not active or not chat or chat != str(message.sender_id) or chat != str(message.chat_id)):
        return "Niet toegestaan voor dit gesprek."
    local = (clock + timedelta(minutes=15)).astimezone(zone)
    if _inside_quiet_hours(local.time(), policy.quiet_start, policy.quiet_end):
        day = local.date() + timedelta(days=int(local.time() >= policy.quiet_start))
        local = datetime.combine(day, policy.quiet_end, tzinfo=zone)
    due = postpone_timer(engine, scope, principal, chat, notification_id, now=clock, due=local.astimezone(UTC))
    if due is None:
        return "Herinnering niet gevonden of al afgehandeld. Net ontvangen? Tik dan nog eens."
    day_label = "morgen " if local.date() != clock.astimezone(zone).date() else ""
    return f"Je herinnering staat op {day_label}{local:%H.%M}."
