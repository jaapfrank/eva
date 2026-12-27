"""Adapter for the optional Rust conversation loop, with no error-time replay."""

from importlib import import_module


def _load():
    try:
        native = import_module("eva_dialogue_rs")
    except ModuleNotFoundError as error:
        if error.name != "eva_dialogue_rs":
            raise
        return import_module("eva.bootstrap.dialogue_compat")
    if native.INTERFACE_VERSION != 2:
        raise ImportError("Incompatible Eva dialogue library")
    return native


backend = _load()
# A rolling upgrade may still have the v2 library with only the inner loop.
# Select once at import. No failed request is ever retried on another backend.
channels = (backend if getattr(backend, "CHANNEL_VERSION", None) == 1
            else import_module("eva.bootstrap.dialogue_channels"))


def inside(scope, callback, *args):
    """Use Python's with protocol, including traceback and ContextVar cleanup."""
    with scope:
        return callback(*args)
