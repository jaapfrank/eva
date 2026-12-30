"""DST-safe 5-field cron parser and next-fire UTC calculator using stdlib ZoneInfo."""

from __future__ import annotations

from dataclasses import dataclass
import os

from eva.application import task_runtime
from datetime import datetime, timezone as timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Europe/Amsterdam"


@dataclass(frozen=True, slots=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0=Mon .. 6=Sun (Python weekday())
    dom_wild: bool
    dow_wild: bool


def parse_cron_expression(expr: str) -> CronSpec:
    """Parse a standard 5-field cron expression (`min hour dom mon dow`)."""
    return task_runtime.engine().cron_parse(expr, CronSpec)


def resolve_timezone(tz_name: str | None) -> ZoneInfo:
    name = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {name}") from exc


def configured_timezone(*, fallback: str | None = None) -> ZoneInfo:
    """Use the installed conversation zone, then older household settings."""
    for setting in ("EVA_CONVERSATION_TIMEZONE", "EVA_TIMEZONE", "TZ"):
        name = os.environ.get(setting, "").strip()
        if name:
            try:
                return resolve_timezone(name)
            except ValueError:
                continue
    return resolve_timezone(fallback)


def next_cron_fire_utc(expr: str, tz_name: str, after_utc: datetime) -> datetime:
    """Compute the next DST-safe UTC fire timestamp strictly after `after_utc`.

    - Fall-back fold: fires once on fold=0 (never fires twice for the repeated local hour).
    - Spring-forward gap: snaps cleanly to the first valid post-gap instant.
    """
    return task_runtime.engine().cron_next(expr, tz_name, after_utc)


__all__ = [
    "CronSpec",
    "configured_timezone",
    "DEFAULT_TIMEZONE",
    "next_cron_fire_utc",
    "parse_cron_expression",
    "resolve_timezone",
]
