"""Single Rust backend for channel dispatch and conversation execution."""

from eva.application.task_runtime import engine

backend = engine()


def inside(scope, callback, *args):
    """Use Python's with protocol, including traceback and ContextVar cleanup."""
    with scope:
        return callback(*args)
