"""Read only Home Assistant appointments in an authorized wall-board projection.

The caller supplies the wall projection reader and a live, per-turn admission
check. This module does not authenticate a speaker or grant a model authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date
import re
from typing import Any

_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_MAX_EVENTS = 5


def read_wall_calendar_day(
    read_projection: Callable[[], Mapping[str, Any]],
    *,
    day: date,
    check_turn: Callable[[], bool],
) -> dict[str, Any]:
    """Project the current wall's visible HA titles/times for one local day."""
    if type(day) is not date or not check_turn():
        return {"ok": False, "reason": "wall_calendar_not_authorized"}

    board = read_projection()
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

    if not events:
        # The wall treats a failed calendar request as no rows, so absence
        # from this projection cannot prove that the Home Assistant day is empty.
        return {"ok": False, "reason": "wall_calendar_no_confirmed_rows"}

    return {
        "ok": True, "local_date": local_day, "events": events[:_MAX_EVENTS],
        "truncated": len(events) > _MAX_EVENTS,
    }
