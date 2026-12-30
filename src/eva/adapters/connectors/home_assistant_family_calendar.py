'''Bounded read of the operator-selected shared Home Assistant calendar.

This connector does not grant tool authority or choose what counts as shared.
The caller must already be authorized for the family calendar, and pass only
the entity resolved from trusted installation configuration, never model input.
'''

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, date, datetime, tzinfo
import os
import re
from typing import Any
from eva.application.task_runtime import engine


FAMILY_CALENDAR_ENV = "EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY"
_HOME_ASSISTANT_CALENDAR_ENTITY = re.compile(r"calendar\.[a-z0-9_]{1,120}")


def configured_family_calendar_entity(explicit_entity: str | None = None) -> str | None:
    '''Return only an explicitly selected calendar from operator configuration.'''
    raw = os.environ.get(FAMILY_CALENDAR_ENV, "") if explicit_entity is None else explicit_entity
    entity_id = raw.strip() if isinstance(raw, str) else ""
    if not _HOME_ASSISTANT_CALENDAR_ENTITY.fullmatch(entity_id):
        return None
    return entity_id


class CalendarScopeRequired(ValueError):
    """The dates are valid for one selected calendar, but not a broad read."""


def calendar_dates(label: object, today: date, *, targeted_owner: bool = False) -> tuple[date | None, date | None]:
    """Parse an optional day or inclusive local interval before any provider I/O."""
    return engine().ha_calendar_dates(label, today, targeted_owner)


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
    return engine().ha_calendar_read(locals())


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
