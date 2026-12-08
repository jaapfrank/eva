'''Bounded read of the operator-selected shared Home Assistant calendar.

This connector does not grant tool authority or choose what counts as shared.
The caller must already be authorized for the family calendar, and pass only
the entity resolved from trusted installation configuration, never model input.
'''

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import date, datetime, time, timedelta, tzinfo
from heapq import nsmallest
import json
import os
import re
from typing import Any
from urllib.parse import urlencode


FAMILY_CALENDAR_ENV = "EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY"
_HOME_ASSISTANT_CALENDAR_ENTITY = re.compile(r"calendar\.[a-z0-9_]{1,120}")
_MAX_CALENDAR_RESPONSE_BYTES = 256 * 1024
_MAX_RESULTS_FOR_SORTING = 250
_TIMEOUT_SECONDS = 2.0


def configured_family_calendar_entity(explicit_entity: str | None = None) -> str | None:
    '''Return only an explicitly selected calendar from operator configuration.'''
    raw = os.environ.get(FAMILY_CALENDAR_ENV, "") if explicit_entity is None else explicit_entity
    entity_id = raw.strip() if isinstance(raw, str) else ""
    if not _HOME_ASSISTANT_CALENDAR_ENTITY.fullmatch(entity_id):
        return None
    return entity_id


def _failure(reason: str) -> dict[str, Any]:
    return {"ok": False, "reason": reason, "events": []}


def _calendar_time(value: object, zone: tzinfo) -> tuple[datetime, bool]:
    if not isinstance(value, Mapping):
        raise ValueError("Invalid calendar event time")
    if set(value) == {"date"} and isinstance(raw_date := value["date"], str) and len(raw_date) == 10:
        return datetime.combine(date.fromisoformat(raw_date), time.min, tzinfo=zone), True
    if set(value) == {"dateTime"} and isinstance(raw_dt := value["dateTime"], str) and len(raw_dt) <= 48:
        dt = datetime.fromisoformat(raw_dt)
        if dt.utcoffset() is not None:
            return dt.astimezone(zone), False
    raise ValueError("Invalid calendar event time")


def _eligible_calendar_events(
    rows: list[Any], zone: tzinfo, lower: datetime, cutoff: datetime, *, day_window: bool,
) -> Iterator[tuple[datetime, datetime, bool, dict[str, Any]]]:
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid calendar event")
        start, all_day = _calendar_time(row.get("start"), zone)
        end, end_all_day = _calendar_time(row.get("end"), zone)
        if all_day != end_all_day or end < start:
            raise ValueError("Invalid calendar event range")
        in_window = start < cutoff and end > lower if day_window else lower <= start < cutoff
        if in_window:
            yield start, end, all_day, row


def read_family_calendar(
    request: Callable[[str, str, float], tuple[int, bytes]],
    *,
    entity_id: str | None,
    now: datetime,
    days: int = 14,
    limit: int = 1,
    local_day: date | None = None,
    include_location: bool = False,
) -> dict[str, Any]:
    '''Fetch upcoming events or an explicit local-day window from one authorized source.

    Includes only European-style dates/times as represented by the supplied
    local zone and no descriptions, identifiers or other calendars.
    HTTP errors are never reported as an empty calendar.
    '''
    if not isinstance(entity_id, str) or not _HOME_ASSISTANT_CALENDAR_ENTITY.fullmatch(entity_id):
        return _failure("family_calendar_not_configured")
    zone = now.tzinfo
    max_limit = 60 if include_location else 5
    if (zone is None or now.utcoffset() is None or type(days) is not int or not 1 <= days <= 31
            or type(limit) is not int or not 1 <= limit <= max_limit):
        raise ValueError("Calendar query requires local time, 1..31 days and 1..5 results")
    if local_day is None:
        lower, cutoff = now, now + timedelta(days=days)
    else:
        if type(local_day) is not date or abs((local_day - now.date()).days) > 31:
            raise ValueError("Calendar day is outside the bounded selection")
        lower = datetime.combine(local_day, time.min, tzinfo=zone)
        cutoff = datetime.combine(local_day + timedelta(days=1), time.min, tzinfo=zone)
    params = urlencode({"start": lower.isoformat(), "end": cutoff.isoformat()})
    try:
        status, raw = request("GET", f"/api/calendars/{entity_id}?{params}", _TIMEOUT_SECONDS)
    except OSError:
        return _failure("family_calendar_unavailable")
    if status != 200:
        return _failure("family_calendar_unavailable")
    if not isinstance(raw, bytes) or len(raw) > _MAX_CALENDAR_RESPONSE_BYTES:
        return _failure("family_calendar_invalid_response")
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list) or len(rows) > _MAX_RESULTS_FOR_SORTING:
            raise ValueError("Invalid calendar response")
        # Keep one extra entry only when we need to report truncation. nsmallest
        # consumes the whole iterator, so a malformed late row still fails the read.
        candidates = nsmallest(
            limit + (1 if local_day is not None else 0),
            _eligible_calendar_events(rows, zone, lower, cutoff, day_window=local_day is not None),
            key=lambda candidate: candidate[0],
        )
    except ValueError:
        return _failure("family_calendar_invalid_response")
    events: list[dict[str, Any]] = []
    for start, end, all_day, row in candidates[:limit]:
        summary = row.get("summary")
        title = " ".join(summary.split())[:120] if isinstance(summary, str) else ""
        event: dict[str, Any] = {
            "summary": title or "(Afspraak zonder titel)",
            "start_iso": start.date().isoformat() if all_day else start.isoformat(),
            "end_iso": end.date().isoformat() if all_day else end.isoformat(),
            "all_day": all_day,
        }
        if include_location:
            location = row.get("location")
            event["location"] = " ".join(location.split())[:160] if isinstance(location, str) else ""
        events.append(event)
    output: dict[str, Any] = {"ok": True, "events": events}
    if local_day is not None:
        output.update(local_date=local_day.isoformat(), truncated=len(candidates) > limit)
    return output


def read_calendar_events_with_location(
    request: Callable[[str, str, float], tuple[int, bytes]],
    *,
    entity_id: str | None,
    now: datetime,
    days: int = 14,
    limit: int = 30,
) -> dict[str, Any]:
    '''Read upcoming calendar events including sanitized `location` for route/briefing scheduling.'''
    return read_family_calendar(
        request,
        entity_id=entity_id,
        now=now,
        days=max(1, min(31, int(days))),
        limit=max(1, min(60, int(limit))),
        include_location=True,
    )
