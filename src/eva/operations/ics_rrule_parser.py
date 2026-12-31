"""RFC 5545 `VCALENDAR` / `VEVENT` parser (`LOCATION`, `TZID`, `EXDATE`, `RECURRENCE-ID`, `RRULE`) (#192)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, time, timedelta
from heapq import nsmallest
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from eva.application.task_runtime import engine

DEFAULT_TZ_NAME = "Europe/Amsterdam"


def _safe_zone(tz_name: str | None) -> ZoneInfo:
    raw = (tz_name or DEFAULT_TZ_NAME).strip() or DEFAULT_TZ_NAME
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo(DEFAULT_TZ_NAME)


def _unescape_ics(val: str) -> str:
    out = val.replace("\\n", " ").replace("\\N", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    return re.sub(r"\s+", " ", out).strip()


def _parse_ics_dt(raw_val: str, params: Mapping[str, str], default_zone: ZoneInfo) -> tuple[datetime, bool]:
    """Parse ICS date/datetime keeping its native `TZID` / `UTC` so DST recurrence rules stay exact."""
    v = raw_val.strip()
    tz_param = params.get("TZID", "")
    zone = _safe_zone(tz_param) if tz_param else default_zone
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", v):
        d = date(int(v[0:4]), int(v[4:6]), int(v[6:8]))
        return datetime.combine(d, time.min, tzinfo=zone), True
    is_utc = v.endswith("Z")
    clean = re.sub(r"[^0-9T]", "", v[:-1] if is_utc else v)
    if len(clean) >= 15 and "T" in clean:
        dt_naive = datetime(int(clean[0:4]), int(clean[4:6]), int(clean[6:8]), int(clean[9:11]), int(clean[11:13]), int(clean[13:15]))
    elif len(clean) >= 13 and "T" in clean:
        dt_naive = datetime(int(clean[0:4]), int(clean[4:6]), int(clean[6:8]), int(clean[9:11]), int(clean[11:13]), 0)
    else:
        raise ValueError(f"Unsupported ICS datetime: {raw_val[:32]}")
    return (dt_naive.replace(tzinfo=UTC) if is_utc else dt_naive.replace(tzinfo=zone)), False


def _parse_duration(raw: str) -> timedelta:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", raw.strip().upper())
    if not m:
        return timedelta(hours=1)
    sign = -1 if m.group(1) == "-" else 1
    return sign * timedelta(
        weeks=int(m.group(2) or 0),
        days=int(m.group(3) or 0),
        hours=int(m.group(4) or 0),
        minutes=int(m.group(5) or 0),
        seconds=int(m.group(6) or 0),
    )


def _expand_rrule_starts(
    start: datetime,
    rrule_str: str,
    *,
    window_start: datetime,
    window_end: datetime,
    default_zone: ZoneInfo,
) -> list[datetime]:
    parts = {kv.split("=", 1)[0].strip().upper(): kv.split("=", 1)[1].strip().upper() for kv in rrule_str.split(";") if "=" in kv}
    freq = parts.get("FREQ", "")
    if freq not in {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}:
        s_def = start.astimezone(default_zone)
        return [s_def] if s_def < window_end else []
    try:
        interval = max(1, min(100, int(parts.get("INTERVAL", "1"))))
    except ValueError:
        interval = 1
    explicit_count: int | None = None
    if "COUNT" in parts:
        try:
            explicit_count = max(1, min(5000, int(parts["COUNT"])))
        except ValueError:
            explicit_count = None
    until_dt: datetime | None = None
    if "UNTIL" in parts:
        try:
            u_dt, u_all_day = _parse_ics_dt(parts["UNTIL"], {}, default_zone)
            u_conv = u_dt.astimezone(default_zone)
            until_dt = u_conv + (timedelta(days=1) - timedelta(seconds=1) if u_all_day else timedelta(0))
        except ValueError:
            until_dt = None

    byday_tokens = [t.strip() for t in parts.get("BYDAY", "").split(",") if t.strip()]
    return engine().ics_recurrences(start, freq, interval, explicit_count or 0, until_dt,
                                    byday_tokens, window_start, window_end, default_zone)


def _slot_key(local: datetime, all_day: bool) -> str:
    return local.date().isoformat() if all_day else local.isoformat()


def parse_ics_events(
    ics_text: str,
    *,
    now: datetime,
    days: int = 14,
    tz_name: str = DEFAULT_TZ_NAME,
    limit: int = 60,
) -> list[dict[str, Any]]:
    """Parse RFC 5545 `VCALENDAR` text with `LOCATION`, `TZID`, `EXDATE`, `RECURRENCE-ID` & `RRULE` expansion."""
    zone = _safe_zone(tz_name)
    now_local = now.astimezone(zone) if now.tzinfo else now.replace(tzinfo=zone)
    win_start = datetime.combine(now_local.date(), time.min, tzinfo=zone)
    win_end = win_start + timedelta(days=max(1, min(90, int(days))))
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text or "")

    raw_blocks = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, flags=re.DOTALL | re.IGNORECASE)
    parsed_blocks: list[dict[str, Any]] = []
    overridden_slots: set[tuple[str, str]] = set()

    for blk in raw_blocks[:600]:
        props: dict[str, tuple[str, dict[str, str]]] = {}
        exdates: set[str] = set()
        for raw_ln in blk.splitlines():
            ln = raw_ln.strip()
            if not ln or ":" not in ln:
                continue
            head, val = ln.split(":", 1)
            segs = head.split(";")
            pname = segs[0].strip().upper()
            p_map = {s.split("=", 1)[0].strip().upper(): s.split("=", 1)[1].strip().strip('"') for s in segs[1:] if "=" in s}
            if pname == "EXDATE":
                for piece in val.split(","):
                    if piece.strip():
                        try:
                            ex_dt, ex_all = _parse_ics_dt(piece.strip(), p_map, zone)
                            ex_loc = ex_dt.astimezone(zone)
                            exdates.add(_slot_key(ex_loc, ex_all))
                        except ValueError:
                            pass
            else:
                props[pname] = (val.strip(), p_map)

        # A cancelled instance can omit DTSTART. Only an explicit UID and a
        # valid recurrence identifier may suppress an existing occurrence.
        uid = _unescape_ics(props.get("UID", ("", {}))[0])
        cancelled = props.get("STATUS", ("", {}))[0].upper() == "CANCELLED"
        rec_id = props.get("RECURRENCE-ID")
        rec_key = ""
        if rec_id and uid:
            try:
                at, whole_day = _parse_ics_dt(*rec_id, zone)
                rec_key = _slot_key(at.astimezone(zone), whole_day)
            except ValueError:
                pass
        if cancelled:
            if rec_key:
                overridden_slots.add((uid, rec_key))
            continue
        if "DTSTART" not in props:
            continue
        try:
            dt_start, all_day = _parse_ics_dt(props["DTSTART"][0], props["DTSTART"][1], zone)
        except ValueError:
            continue
        if "DTEND" in props:
            try:
                dt_end, _ = _parse_ics_dt(props["DTEND"][0], props["DTEND"][1], zone)
            except ValueError:
                dt_end = dt_start + (timedelta(days=1) if all_day else timedelta(hours=1))
        elif "DURATION" in props:
            dt_end = dt_start + _parse_duration(props["DURATION"][0])
        else:
            dt_end = dt_start + (timedelta(days=1) if all_day else timedelta(hours=1))
        duration = max(timedelta(0), dt_end - dt_start)
        if rec_key:
            overridden_slots.add((uid, rec_key))
        parsed_blocks.append(
            {
                "uid": uid[:120] or f"ics-{len(parsed_blocks)}",
                "series_id": uid,
                "summary": _unescape_ics(props.get("SUMMARY", ("", {}))[0])[:140] or "(Afspraak)",
                "location": _unescape_ics(props.get("LOCATION", ("", {}))[0])[:160],
                "dt_start": dt_start,
                "duration": duration,
                "all_day": all_day,
                "rrule": props.get("RRULE", ("", {}))[0],
                "exdates": exdates,
                "is_override": bool(rec_key),
            }
        )

    def eligible_slots() -> Iterator[tuple[datetime, datetime, str, dict[str, Any]]]:
        for item in parsed_blocks:
            dt_start, all_day, duration = item["dt_start"], item["all_day"], item["duration"]
            starts = (
                _expand_rrule_starts(dt_start, item["rrule"], window_start=win_start - duration,
                    window_end=win_end, default_zone=zone)
                if item["rrule"] and not item["is_override"] else [dt_start.astimezone(zone)]
            )
            for occ_start in starts:
                occ_end = occ_start + duration
                if (occ_end <= now_local and not all_day) or occ_start >= win_end or occ_end <= win_start:
                    continue
                slot_key = _slot_key(occ_start, all_day)
                if slot_key in item["exdates"] or (not item["is_override"] and (item["series_id"], slot_key) in overridden_slots):
                    continue
                yield occ_start, occ_end, slot_key, item

    # Stable ties preserve feed order; serialize only the bounded result.
    selected = nsmallest(max(1, min(120, int(limit))), eligible_slots(), key=lambda slot: slot[0])
    events: list[dict[str, Any]] = []
    for occ_start, occ_end, s_iso, item in selected:
        all_day = item["all_day"]
        events.append({
            "uid": item["uid"],
            "summary": item["summary"],
            "location": item["location"],
            "start": s_iso,
            "start_iso": s_iso,
            "end_iso": _slot_key(occ_end, all_day),
            "date": occ_start.strftime("%Y-%m-%d"),
            "start_time": "" if all_day else occ_start.strftime("%H:%M"),
            "end_time": "" if all_day else occ_end.strftime("%H:%M"),
            "all_day": all_day,
        })
    return events


__all__ = ["DEFAULT_TZ_NAME", "_safe_zone", "parse_ics_events"]
