"""Read only Home Assistant appointments in an authorized wall-board projection.

The caller supplies the wall projection reader and a live, per-turn admission
check. This module does not authenticate a speaker or grant a model authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
import re
from typing import Any

_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_MAX_EVENTS = 5


@dataclass
class WallCalendarCoverage:
    """Optional internal evidence, not part of the public wall snapshot."""

    first: date | None = None
    last: date | None = None
    sources: int = 0
    complete_sources: int = 0

    def covers(self, day: date) -> bool:
        return bool(
            self.sources and self.sources == self.complete_sources
            and self.first is not None and self.last is not None
            and self.first <= day <= self.last
        )


def read_wall_calendar_day(
    read_projection: Callable[[WallCalendarCoverage], Mapping[str, Any]],
    *,
    day: date,
    check_turn: Callable[[], bool],
) -> dict[str, Any]:
    """Project the current wall's visible HA titles/times for one local day."""
    if type(day) is not date or not check_turn():
        return {"ok": False, "reason": "wall_calendar_not_authorized"}

    coverage = WallCalendarCoverage()
    board = read_projection(coverage)
    if not check_turn():
        return {"ok": False, "reason": "wall_calendar_not_authorized"}

    cfg, ha = board.get("config"), board.get("home_assistant")
    widgets = cfg.get("widgets") if isinstance(cfg, Mapping) else None
    if not isinstance(widgets, list) or not any(
        isinstance(widget, Mapping) and widget.get("type") == "calendar"
        and widget.get("enabled") is True
        for widget in widgets
    ):
        return {"ok": False, "reason": "wall_calendar_not_visible"}
    rows = board.get("events")
    if not isinstance(ha, Mapping) or ha.get("connected") is not True or not isinstance(rows, list):
        return {"ok": False, "reason": "wall_calendar_unavailable"}

    local_day = day.isoformat()
    events = []
    for row in rows:
        if not isinstance(row, Mapping) or row.get("source") != "home_assistant" or row.get("date") != local_day:
            continue
        raw_title = row.get("title")
        if not isinstance(raw_title, str) or not (title := " ".join(raw_title.split())[:120]):
            continue
        all_day = row.get("all_day") is True
        entry: dict[str, Any] = {"title": title, "all_day": all_day}
        if not all_day:
            raw_time = row.get("start_time")
            if isinstance(raw_time, str) and _TIME.fullmatch(raw_time):
                entry["start_time"] = raw_time
        events.append(entry)
        if len(events) > _MAX_EVENTS:
            break

    complete = coverage.covers(day)
    if not events and not complete:
        # Missing rows could also be a failed read, a capped feed or an
        # out-of-window date. Only fresh coverage can confirm an empty day.
        return {"ok": False, "reason": "wall_calendar_no_confirmed_rows"}

    return {
        "ok": True, "local_date": local_day, "events": events[:_MAX_EVENTS],
        "truncated": len(events) > _MAX_EVENTS, "complete": complete,
    }
