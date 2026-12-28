"""Choose the installed task engine before any claim or external effect."""
from functools import cache
from importlib import import_module


@cache
def engine():
    native = import_module("eva_dialogue_rs")
    if native.INTERFACE_VERSION != 2 or any(
        getattr(native, feature, None) != 1 for feature in (
            "TASK_RUNTIME_VERSION", "SENSORY_AGE_VERSION", "INITIATIVE_VERSION",
            "HEARTBEAT_CONDITION_VERSION", "ROOM_SIGNAL_VERSION", "MICROPHONE_VERSION",
            "RECALL_SIZE_VERSION", "RECORDER_VERSION",
        )
    ) or not all(
        callable(getattr(native, name, None))
        for name in (
            "expression_once", "sensory_once", "revalidate_once",
            "cron_next", "cron_parse",
            "routine_decision", "fit_private_recall",
            "heartbeat_tick", "execute_trigger", "ingest_event", "room_decay", "room_ingest",
            "mail", "calendar", "state_key", "stale_batch",
            "initiative_once", "idle_capacity", "recorder_matches", "sample_decision", "publication", "speaker_fresh",
        )
    ):
        raise ImportError("Incompatible Eva background task library")
    return native


def require_runtime() -> None:
    """Reject mixed releases before acknowledging work or a cached health probe."""
    dialogue = engine()
    text = import_module("eva_text_rs")
    versions = getattr(dialogue, "DIRECT_CYCLE_VERSION", None), getattr(text, "RENDER_PARTS_VERSION", None)
    if versions != (1, 1) or any(
        not callable(getattr(text, name, None)) for name in (
            "presence_lookup", "presence_store", "presence_forget",
            "memory_run", "memory_recover", "memory_reflection_candidates",
            "voice_request", "voice_created", "voice_completion",
            "SpeechChunks", "spoken_text", "render_parts", "literal_parts",
        )
    ):
        raise ImportError("Install the matching Eva Rust runtime before starting the service")
