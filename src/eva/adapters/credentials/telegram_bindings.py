"""Read the existing trusted Telegram principal binding file."""
import hashlib
import json
import threading
from eva.application.task_runtime import engine
from eva.adapters.credentials.runtime_files import read_runtime_secret_file
from eva.application.telegram_ingress import TelegramPrincipalBinding, TelegramPrincipalBindings

_BINDINGS_LOCK = threading.Lock()
_BINDINGS_CACHE: dict[tuple[str, str], TelegramPrincipalBindings] = {}


def load_principal_bindings(path_value: str) -> TelegramPrincipalBindings:
    raw = read_runtime_secret_file(
        path_value, setting_name="EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE"
    )
    cache_key = (path_value, hashlib.sha256(raw.encode("utf-8")).hexdigest())
    with _BINDINGS_LOCK:
        cached = _BINDINGS_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("Telegram principal bindings are invalid JSON") from error
    result = engine().telegram_bindings(decoded, TelegramPrincipalBinding, TelegramPrincipalBindings)
    with _BINDINGS_LOCK:
        if len(_BINDINGS_CACHE) >= 32:
            _BINDINGS_CACHE.pop(next(iter(_BINDINGS_CACHE)))
        _BINDINGS_CACHE[cache_key] = result
    return result


