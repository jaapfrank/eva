"""One private digital work slot per local date, following Eva's native cron rules."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta

from eva.application.cron_schedule import next_cron_fire_utc, resolve_timezone
from eva.contracts.timestamps import parse_utc_timestamp


def next_daily(rule, after):
    hour, minute = rule["daily_at"].split(":")
    return next_cron_fire_utc(f"{minute} {hour} * * *", rule["timezone"], after)


def _on_date(rule, zone, day):
    # Starting before midnight also includes a 00:00 run and lets cron resolve
    # nonexistent local times and the first occurrence of a repeated hour.
    midnight = datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
    return next_daily(rule, midnight - timedelta(seconds=1))


def validate(rule, run_at):
    if set(rule) != {"daily_at", "timezone", "grace_minutes"}:
        raise ValueError("daily work needs a time, timezone and nullable grace period")
    at, name, grace = rule["daily_at"], rule["timezone"], rule["grace_minutes"]
    if (not isinstance(at, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at)
            or not isinstance(name, str) or len(name) > 128
            or not re.fullmatch(r"(?:UTC|[A-Za-z]+(?:/[A-Za-z0-9_+-]+)+)", name)
            or not isinstance(run_at, str)
            or grace is not None and (type(grace) is not int or not 1 <= grace <= 43_200)):
        raise ValueError("daily work needs HH:MM, an IANA timezone and a valid UTC start and grace")
    zone = resolve_timezone(name)
    due = parse_utc_timestamp(run_at)
    try:
        if _on_date(rule, zone, due.astimezone(zone).date()) != due:
            raise ValueError("UTC start must match the requested local time")
    except OverflowError as exc:
        raise ValueError("daily start is outside the supported calendar") from exc


def window(due, rule, now):
    """Count calendar days without replaying every date during a long outage."""
    zone = resolve_timezone(rule["timezone"])
    first = due.astimezone(zone).date()

    def through(cursor):
        if cursor < due:
            return 0, None
        day = cursor.astimezone(zone).date()
        if day <= first:
            return 1, due
        latest = _on_date(rule, zone, day)
        if latest > cursor:
            day -= timedelta(days=1)
            latest = due if day == first else _on_date(rule, zone, day)
        return (day - first).days + 1, latest

    count, latest = through(max(now, due))
    stale = 0
    if rule["grace_minutes"] is not None:
        # A run at the grace boundary is still allowed.
        stale, _ = through(now - timedelta(minutes=rule["grace_minutes"], microseconds=1))
    return count, latest, stale
