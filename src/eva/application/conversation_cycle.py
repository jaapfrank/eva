"""Select the model loop before its first step, never after an exception."""

from importlib import import_module


def _native_cycle():
    try:
        native = import_module("eva_dialogue_rs")
    except ModuleNotFoundError as error:
        if error.name != "eva_dialogue_rs":
            raise
        return None
    if native.INTERFACE_VERSION != 2:
        raise ImportError("Incompatible Eva dialogue library")
    # Earlier compatible versions implement the channel loop only.
    if getattr(native, "MODEL_CYCLE_VERSION", None) is None:
        return None
    if native.MODEL_CYCLE_VERSION != 1:
        raise ImportError("Incompatible Eva model cycle")
    return native.run_model_cycle


run_model_cycle = _native_cycle()
if run_model_cycle is None:
    from eva.application.conversation_cycle_compat import run_model_cycle
