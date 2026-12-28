"""Bound overdue private work to one useful run on the original interval or local calendar."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from eva.adapters.postgres.scheduled_calendar import expired, normalize as normalize, window as _window
from eva.adapters.postgres import scheduled_work_watch as watch
from eva.adapters.postgres.delegated_work import DelegatedWorkNotFound
from eva.adapters.postgres.operational_timeline import transition_timeline_thread
from eva.contracts.base import JsonValue
from eva.contracts.timestamps import parse_utc_timestamp


def policy(request):
    return {key: request[key] for key in ("repeat_minutes", "grace_minutes") if key in request}


def receipt(row, request, now):
    # A short polling delay is not a missed minute. Ordinary runs keep their
    # established task and payload. The reservation freezes all recovery input.
    if not request.get("repeat_minutes") or now - row.deadline < timedelta(minutes=1):
        return {}
    return {"catch_up": _window(row.deadline, request, now)}


def forward(reserved):
    return {"catch_up": reserved["catch_up"]} if "catch_up" in reserved else {}


def view(conn, scope, row, request):
    visible = policy(request)
    if not visible or row.phase not in {"scheduled", "launching"} or row.revision == 1:
        return visible
    saved = watch.current_event(
        conn, scope, row, "SCHEDULED_WORK_WATCH_CHECKED", "SCHEDULED_WORK_LAUNCH_RESERVED",
        "SCHEDULED_WORK_ADMITTED", "SCHEDULED_WORK_SKIPPED",
    )
    return {**visible, **forward(saved)}


def expire(scheduler, conn, row, request, reserved=None):
    """Advance stale slots atomically under the existing schedule lock, without an admission."""
    rule = request.get("repeat_minutes")
    grace = (rule if isinstance(rule, dict) else request).get("grace_minutes")
    if grace is None:
        return False
    now = scheduler.service.now()
    # A previously reserved change belongs to its own time window. A later
    # in-time window needs a fresh observation, not the old reserved source.
    cursor = now if reserved is None else parse_utc_timestamp(reserved["admission_time"])
    record = expired(row.deadline, request, cursor, now)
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
        data["watch_state"] = watch.progress(conn, scheduler.scope, previous, request)
        event = "SCHEDULED_WORK_WATCH_CHECKED"
    transition_timeline_thread(
        conn, scheduler.scope, thread_id=row.thread_id, expected_revision=row.revision,
        checkpoint_id=f"{row.thread_id}:skipped:{row.revision}", operation_id=previous_id,
        phase="scheduled", status="active", event_type=event, occurred_at=now,
        deadline=watch.next_slot(row.deadline, request["repeat_minutes"], cursor), data=data,
    )
    return True


def next_slot(row, repeat, work_view, finished):
    """Preserve rounds missed *after* a committed admission, including on recovery."""
    created = work_view.get("created_at")
    admitted = parse_utc_timestamp(created) if created else finished
    return watch.next_slot(row.deadline, repeat, admitted)


def annotate(task, reserved):
    """Only add a time window, no permissions, guessed observations or repeated side effects."""
    info = reserved.get("catch_up")
    if info is None:
        return task
    from eva.operations.website_session import MARKER

    if task.endswith(MARKER):
        return task
    window = (f"het moment van {info['from_utc']}" if info["due_count"] == 1 else
              f"{info['due_count']} geplande momenten van {info['from_utc']} tot en met {info['latest_utc']}")
    note = f"\nInhaalronde voor {window}. "
    if info["expired_count"]:
        note += f"Aantal verlopen momenten aan het begin van de periode is {info['expired_count']}. "
    note += (
        "Controleer wat nog relevant is en wat al is afgehandeld. Geef één actuele uitkomst. "
        "Herhaal geen eerdere acties. Voer verlopen acties niet uit."
    )
    return task + note if len((task + note).encode()) <= 16_384 else task
