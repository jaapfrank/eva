"""Single Rust backend for channel dispatch and conversation execution."""

from importlib import import_module


def _load():
    native = import_module("eva_dialogue_rs")
    if native.INTERFACE_VERSION != 2 or getattr(native, "CHANNEL_VERSION", None) != 1:
        raise ImportError("Incompatible Eva dialogue library")
    return native


backend = _load()


def inside(scope, callback, *args):
    """Use Python's with protocol, including traceback and ContextVar cleanup."""
    with scope:
        return callback(*args)
