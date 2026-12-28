"""DST-safe 5-field cron parser and next-fire UTC calculator using stdlib ZoneInfo."""

from __future__ import annotations

from dataclasses import dataclass

from eva.application import task_runtime
from datetime import datetime, timedelta, timezone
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


def _parse_cron_field(raw: str, lo: int, hi: int, *, is_dow: bool = False) -> frozenset[int]:
    out: set[int] = set()
    for part in raw.strip().split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"Empty cron token in {raw!r}")
        step = 1
        has_step = "/" in token
        if has_step:
            base, step_raw = token.split("/", 1)
            step = int(step_raw)
            if step <= 0:
                raise ValueError(f"Invalid cron step: {step}")
        else:
            base = token
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            s_raw, e_raw = base.split("-", 1)
            start, end = int(s_raw), int(e_raw)
        elif has_step:
            start, end = int(base), hi
        else:
            start = end = int(base)
        if start < lo or end > hi or start > end:
            raise ValueError(f"Cron range {start}-{end} outside {lo}..{hi}")
        if is_dow:
            for v in range(start, end + 1, step):
                out.add(6 if v in (0, 7) else v - 1)
        else:
            out.update(range(start, end + 1, step))
    if not out:
        raise ValueError(f"Empty cron field: {raw!r}")
    return frozenset(out)


def parse_cron_expression(expr: str) -> CronSpec:
    """Parse a standard 5-field cron expression (`min hour dom mon dow`)."""
    if task_runtime.engine is not None:
        return task_runtime.engine.cron_parse(expr, CronSpec)
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError("Cron expression must have exactly 5 fields: min hour dom mon dow")
    return CronSpec(
        minutes=_parse_cron_field(parts[0], 0, 59),
        hours=_parse_cron_field(parts[1], 0, 23),
        days=_parse_cron_field(parts[2], 1, 31),
        months=_parse_cron_field(parts[3], 1, 12),
        weekdays=_parse_cron_field(parts[4], 0, 7, is_dow=True),
        dom_wild=(parts[2].strip() == "*"),
        dow_wild=(parts[4].strip() == "*"),
    )


def resolve_timezone(tz_name: str | None) -> ZoneInfo:
    name = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {name}") from exc


def _day_matches(spec: CronSpec, local_dt: datetime) -> bool:
    dom_ok = local_dt.day in spec.days
    dow_ok = local_dt.weekday() in spec.weekdays
    if spec.dom_wild and spec.dow_wild:
        return True
    if spec.dom_wild:
        return dow_ok
    if spec.dow_wild:
        return dom_ok
    return dom_ok or dow_ok


def next_cron_fire_utc(expr: str, tz_name: str, after_utc: datetime) -> datetime:
    """Compute the next DST-safe UTC fire timestamp strictly after `after_utc`.

    - Fall-back fold: fires once on fold=0 (never fires twice for the repeated local hour).
    - Spring-forward gap: snaps cleanly to the first valid post-gap instant.
    """
    if task_runtime.engine is not None:
        return task_runtime.engine.cron_next(expr, tz_name, after_utc)
    spec = parse_cron_expression(expr)
    tz = resolve_timezone(tz_name)
    after = after_utc.astimezone(timezone.utc) if after_utc.tzinfo else after_utc.replace(tzinfo=timezone.utc)
    local_start = after.astimezone(tz).replace(second=0, microsecond=0)
    year, month, day = local_start.year, local_start.month, local_start.day
    hour, minute = local_start.hour, local_start.minute

    max_year = year + 8
    while year <= max_year:
        if month not in spec.months:
            month += 1
            if month > 12:
                month, year = 1, year + 1
            day, hour, minute = 1, 0, 0
            continue
        try:
            day_probe = datetime(year, month, day, 0, 0, tzinfo=tz)
        except ValueError:
            month += 1
            if month > 12:
                month, year = 1, year + 1
            day, hour, minute = 1, 0, 0
            continue
        if not _day_matches(spec, day_probe):
            nxt = day_probe.date() + timedelta(days=1)
            year, month, day, hour, minute = nxt.year, nxt.month, nxt.day, 0, 0
            continue
        for h in sorted(spec.hours):
            if h < hour:
                continue
            for m in sorted(spec.minutes):
                if h == hour and m < minute:
                    continue
                cand_wall = datetime(year, month, day, h, m, tzinfo=tz, fold=0)
                cand_utc = cand_wall.astimezone(timezone.utc)
                roundtrip = cand_utc.astimezone(tz)
                if (roundtrip.hour, roundtrip.minute) != (h, m):
                    post_gap = datetime(
                        roundtrip.year, roundtrip.month, roundtrip.day, roundtrip.hour, 0, tzinfo=tz, fold=0
                    )
                    cand_utc = post_gap.astimezone(timezone.utc)
                if cand_utc > after:
                    return cand_utc
        nxt = day_probe.date() + timedelta(days=1)
        year, month, day, hour, minute = nxt.year, nxt.month, nxt.day, 0, 0
    raise ValueError(f"No valid future cron fire time found for {expr!r}")


__all__ = [
    "CronSpec",
    "DEFAULT_TIMEZONE",
    "next_cron_fire_utc",
    "parse_cron_expression",
    "resolve_timezone",
]
