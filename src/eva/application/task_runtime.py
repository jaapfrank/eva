"""Choose the installed task engine before any claim or external effect."""
from importlib import import_module


def _load():
    try:
        native = import_module("eva_dialogue_rs")
    except ModuleNotFoundError as error:
        if error.name != "eva_dialogue_rs":
            raise
        return None
    version = getattr(native, "TASK_RUNTIME_VERSION", None)
    if version is None:
        return None  # Source installations and previous v2 builds.
    if native.INTERFACE_VERSION != 2 or version != 1 or not all(
        callable(getattr(native, name, None))
        for name in (
            "expression_once", "sensory_once", "revalidate_once",
            "cron_next", "cron_parse",
            "routine_decision", "fit_private_recall",
            "heartbeat_tick", "execute_trigger", "ingest_event",
            "mail", "calendar",
        )
    ):
        raise ImportError("Incompatible Eva background task library")
    return native


engine = _load()
