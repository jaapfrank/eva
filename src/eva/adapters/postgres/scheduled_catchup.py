"""Bound overdue private work to one useful run on the original interval or local calendar."""

from __future__ import annotations

from types import SimpleNamespace

from eva.application.task_runtime import engine
from eva.adapters.postgres import scheduled_work_watch as watch
from eva.adapters.postgres.delegated_work import DelegatedWorkNotFound
from eva.adapters.postgres.operational_timeline import transition_timeline_thread
from eva.contracts.base import JsonValue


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


def expire(scheduler, conn, row, request, reserved=None, admission_time=None):
    """Advance stale slots atomically under the existing schedule lock, without an admission."""
    now = scheduler.service.now()
    # A previously reserved change belongs to its own time window. A later
    # in-time window needs a fresh observation, not the old reserved source.
    cursor = now if reserved is None else admission_time
    record = engine().schedule_expired(row.deadline, request, cursor, now)
    if record is None:
        return False
    previous_id, previous = row.operation_id, row
    if reserved is not None:
        try:
            scheduler._load_work(row.operation_id, request)
        except DelegatedWorkNotFound:
            pass
        else:
            # Admission committed before the planner crashed. Let the normal
            # identity check reconcile it without resetting its budget.
            return False
        previous_id = reserved["prior_id"]
        previous = SimpleNamespace(thread_id=row.thread_id, revision=row.revision - 1)
    data: dict[str, JsonValue] = {"catch_up": record}
    event = "SCHEDULED_WORK_SKIPPED"
    if "watch" in request:
        # Keep the last *processed* source, never the abandoned new value.
        data["watch_state"] = watch.progress(conn, scheduler.scope, previous, request)["watch_state"]
        event = "SCHEDULED_WORK_WATCH_CHECKED"
    transition_timeline_thread(
        conn, scheduler.scope, thread_id=row.thread_id, expected_revision=row.revision,
        checkpoint_id=f"{row.thread_id}:skipped:{row.revision}", operation_id=previous_id,
        phase="scheduled", status="active", event_type=event, occurred_at=now,
        deadline=engine().schedule_next(row.deadline, request["repeat_minutes"], cursor), data=data,
    )
    return True
