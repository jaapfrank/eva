'''Bounded read of the operator-selected shared Home Assistant calendar.

This connector does not grant tool authority or choose what counts as shared.
The caller must already be authorized for the family calendar, and pass only
the entity resolved from trusted installation configuration, never model input.
'''

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, date, datetime, time, timedelta, tzinfo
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
    # Datetimes sharing a ZoneInfo ignore fold when compared directly. On the
    # autumn clock change, compare instants so the second 02:00 follows 02:59.
    lower, cutoff = lower.astimezone(UTC), cutoff.astimezone(UTC)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid calendar event")
        start, all_day = _calendar_time(row.get("start"), zone)
        end, end_all_day = _calendar_time(row.get("end"), zone)
        first, last = start.astimezone(UTC), end.astimezone(UTC)
        if all_day != end_all_day or last < first:
            raise ValueError("Invalid calendar event range")
        in_window = first < cutoff and last > lower if day_window else lower <= first < cutoff
        if in_window:
            yield start, end, all_day, row


class CalendarScopeRequired(ValueError):
    """The dates are valid for one selected calendar, but not a broad read."""


def _check_window(first: date | None, last: date | None, today: date, *, targeted_owner: bool) -> None:
    if type(first) is not date or type(last) is not date:
        raise ValueError("Invalid calendar dates")
    span = (last - first).days
    if (not 0 <= span < 731 or (first - today).days < -31 or last == date.max
            or (last.year, last.month, last.day) > (today.year + 5, today.month, today.day)):
        raise ValueError("Calendar interval outside the bounded selection")
    if not targeted_owner and (span >= 31 or (last - today).days > 31):
        raise CalendarScopeRequired("Select one calendar for an extended window")


def calendar_dates(label: object, today: date, *, targeted_owner: bool = False) -> tuple[date | None, date | None]:
    """Parse an optional day or inclusive local interval before any provider I/O."""
    if label is None:
        return None, None
    pattern = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    if not isinstance(label, str) or not re.fullmatch(rf"{pattern}(?:/{pattern})?", label):
        raise ValueError("Expected a date or date/date")
    start, _, end = label.partition("/")
    first = date.fromisoformat(start)
    last = date.fromisoformat(end) if end else first
    _check_window(first, last, today, targeted_owner=targeted_owner)
    return first, last if end else None


def read_calendar_batch(sources: list[tuple[str, str]], read: Callable[[str], dict[str, Any]]):
    """Bound independent reads and retain the original inventory order and cancellation scope."""
    from eva.application.cancellation import check_cancellation

    def one(entity_id: str) -> dict[str, Any]:
        check_cancellation()
        return read(entity_id)

    if len(sources) < 2:
        return [(name, one(entity_id)) for entity_id, name in sources]
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="eva-calendar") as pool:
        pending = [(name, pool.submit(copy_context().run, one, eid)) for eid, name in sources]
        return [(name, job.result()) for name, job in pending]


def calendar_sort_key(event: dict[str, Any], zone: tzinfo) -> tuple[datetime, str]:
    """Merge timed and all-day events on the local calendar's actual timeline."""
    start = datetime.fromisoformat(event["start_iso"])
    if event["all_day"]:
        start = start.replace(tzinfo=zone)
    return start.astimezone(UTC), event["summary"]


class _PageOverflow(Exception):
    """The provider exceeded a single response bound."""


def _window_events(request, entity_id, zone, lower, cutoff, *, day_window, targeted_owner, query):
    """Split only dense, long single-source reads. Never count an overlapping event twice."""
    from eva.application.cancellation import check_cancellation

    pending = [(lower, cutoff)]
    requests = 0
    while pending:
        check_cancellation()
        start, end = pending.pop()
        requests += 1
        params = urlencode({"start": start.isoformat(), "end": end.isoformat()})
        status, raw = request("GET", f"/api/calendars/{entity_id}?{params}", _TIMEOUT_SECONDS)
        if status != 200:
            raise OSError("Calendar unavailable")
        if not isinstance(raw, bytes):
            raise ValueError("Invalid calendar payload")
        overflow = len(raw) > _MAX_CALENDAR_RESPONSE_BYTES
        rows = [] if overflow else json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError("Invalid calendar response")
        if overflow or len(rows) > _MAX_RESULTS_FOR_SORTING:
            days = (end.date() - start.date()).days
            # Reserve one read for every pending page. Split at local midnight,
            # even on a clock-change weekend. The whole operation is one source.
            if not targeted_owner or days <= 31 or requests + len(pending) + 2 > 12:
                raise _PageOverflow("calendar_response_limit" if overflow else "calendar_event_limit")
            midpoint = start + timedelta(days=days // 2)
            pending.extend(((midpoint, end), (start, midpoint)))
            continue
        for item in _eligible_calendar_events(rows, zone, start, end, day_window=day_window):
            if start != lower and item[0].astimezone(UTC) < start.astimezone(UTC):
                continue
            if query:
                summary = item[3].get("summary")
                if not isinstance(summary, str) or query not in " ".join(summary.split())[:120].casefold():
                    continue
            yield item


def read_family_calendar(
    request: Callable[[str, str, float], tuple[int, bytes]],
    *,
    entity_id: str | None,
    now: datetime,
    days: int = 14,
    limit: int = 1,
    local_day: date | None = None,
    include_location: bool = False,
    local_end_day: date | None = None,
    overview: bool = False,
    targeted_owner: bool = False,
    query: str = "",
) -> dict[str, Any]:
    '''Fetch upcoming events or an inclusive local date window from one authorized source.

    Includes only European-style dates/times as represented by the supplied
    local zone and no descriptions, identifiers or other calendars.
    HTTP errors are never reported as an empty calendar.
    '''
    if not isinstance(entity_id, str) or not _HOME_ASSISTANT_CALENDAR_ENTITY.fullmatch(entity_id):
        return _failure("family_calendar_not_configured")
    zone = now.tzinfo
    max_limit = 60 if include_location else 15 if overview else 5
    if (zone is None or now.utcoffset() is None or type(days) is not int or not 1 <= days <= 31
            or type(limit) is not int or not 1 <= limit <= max_limit):
        raise ValueError("Invalid calendar timezone, duration or result limit")
    if (targeted_owner and (not overview or include_location)) or (query and not targeted_owner):
        raise ValueError("Extended searches require a targeted owner overview")
    if local_day is not None or local_end_day is not None:
        _check_window(local_day, local_day if local_end_day is None else local_end_day, now.date(),
                      targeted_owner=targeted_owner)
    if local_day is None:
        lower, cutoff = now, now + timedelta(days=days)
    else:
        lower = datetime.combine(local_day, time.min, tzinfo=zone)
        cutoff = datetime.combine((local_end_day or local_day) + timedelta(days=1), time.min, tzinfo=zone)
    try:
        # Keep one extra entry only when we need to report truncation. nsmallest
        # consumes the whole iterator, so a malformed late row still fails the read.
        candidates = nsmallest(
            limit + int(overview or local_day is not None),
            _window_events(request, entity_id, zone, lower, cutoff, day_window=local_day is not None,
                           targeted_owner=targeted_owner, query=" ".join(query.split()).casefold()),
            key=lambda candidate: candidate[0].astimezone(UTC),
        )
    except OSError:
        return _failure("family_calendar_unavailable")
    except _PageOverflow as exc:
        if overview:
            return {**_failure(str(exc)), "truncated": True}
        return _failure("family_calendar_invalid_response")
    except (ValueError, OverflowError, RecursionError):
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
    if local_day is not None or overview:
        output["truncated"] = len(candidates) > limit
    if local_day is not None and local_end_day is None:
        output["local_date"] = local_day.isoformat()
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
