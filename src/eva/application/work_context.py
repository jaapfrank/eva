"""Compact authorized task metadata for conversation continuity."""
from datetime import timedelta

from eva.application.task_runtime import engine


def work_context_metadata(rows, now):
    """The caller supplies already-authorized, retained task rows."""
    return engine().work_context_metadata(rows, now, now - timedelta(hours=24))
