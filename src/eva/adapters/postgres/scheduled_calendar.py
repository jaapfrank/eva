"""Private schedule policy backed by the installed Rust calendar engine."""

from eva.application.task_runtime import engine


def normalize(request: dict) -> dict:
    """Preserve old integer schedules and the unmodified model call used for replay."""
    return engine().schedule_normalize(request)


def next_slot(deadline, minutes, now):
    return engine().schedule_next(deadline, minutes, now)


def window(due, request, now):
    return engine().schedule_window(due, request, now)


def expired(due, request, cursor, now):
    return engine().schedule_expired(due, request, cursor, now)
