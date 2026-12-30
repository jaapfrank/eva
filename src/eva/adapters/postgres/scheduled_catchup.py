"""Bound overdue private work to one useful run on the original interval or local calendar."""

from __future__ import annotations

from eva.adapters.postgres import scheduled_work_watch as watch


def policy(request):
    return {key: request[key] for key in ("repeat_minutes", "grace_minutes") if key in request}


def forward(reserved):
    return {"catch_up": reserved["catch_up"]} if "catch_up" in reserved else {}


def view(conn, scope, row, request):
    visible = policy(request)
    active = row.phase in {"scheduled", "launching"}
    if "watch" in request:
        public = visible["watch"] = watch.selector(request["watch"])
        if active:
            saved = watch.progress(conn, scope, row, request)
            state = saved["watch_state"]
            public.update(status=state["status"], checked_at=state["checked_at"])
            visible.update(forward(saved))
    elif visible and active and row.revision != 1:
        saved = watch.current_event(conn, scope, row, *watch.CHECKPOINTS, "SCHEDULED_WORK_SKIPPED")
        visible.update(forward(saved))
    return visible
