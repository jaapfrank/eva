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


def inside(scope, callback, *args):
    """Use Python's with protocol, including traceback and ContextVar cleanup."""
    with scope:
        return callback(*args)
