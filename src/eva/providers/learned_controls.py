"""Private index of verified source bindings. Neither answers nor commands are replayed."""
from __future__ import annotations

import hashlib
import json
import logging
from time import time

from eva.adapters.local_tokenizer import native_text
from eva.application.cancellation import check_cancellation
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.application.direct_contact import current_utterance
from eva.data_paths import core_model_provider_dir
from eva.operations.installer_identity_storage import atomic_write_private, read_private_artifact
from eva.operations.installer_safety import owner_only_lock, require_owner_only_directory
from eva.providers.control_intent import control_intent, device_label, verified_device_reply
from eva.providers.house_lights import is_individual_light, light_request
from eva.providers.reading_intent import reading_intent

# Shared provider parsers called by the native binding engine.
__all__ = [
    "current_utterance", "control_intent", "device_label", "verified_device_reply",
    "is_individual_light", "light_request", "reading_intent",
    "lookup", "first_source", "first_read_result", "learn", "resolve_rows", "invalidate",
    "is_read", "missed", "result",
]
_LOG = logging.getLogger(__name__)


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _call(turn, name, prefix, args, evidence):
    key = _digest([turn.message_id, *evidence])[:32]
    return ConversationActionCall(prefix + key, name, args)


def _entry(turn, endpoint, intent, *, save=None, forget=None):
    kind, subject, _ = intent
    from eva.application.voice_origin import current_origin
    origin = None if kind == "public" else current_origin(turn)
    if origin and not origin.room:
        return None
    station = (origin.device, origin.room) if origin else ()
    key = _digest(["binding-v2", *station, turn.tenant_id, turn.installation_id, turn.principal_id,
                   turn.audience.kind, endpoint, kind, sorted(native_text().learned_terms(subject)) if kind == "read" else subject])
    directory = core_model_provider_dir()
    path = directory / "verified-controls-v1.json"
    if kind == "public":
        key = "public:" + key
    try:
        if save is None and not path.is_file():
            return None
        require_owner_only_directory(directory, error=RuntimeError,
            unavailable_message="controls unavailable", invalid_message="controls require private storage")
        with owner_only_lock(directory / ".verified-controls.lock", error=RuntimeError,
                             unavailable_message="controls busy"):
            store = json.loads(read_private_artifact(path, label="verified controls")) if path.exists() else {}
            if not isinstance(store, dict):
                return None
            now = int(time())
            item = store.get(key)
            if save is None and forget is None:
                if isinstance(item, dict) and item["until"] > now:
                    return item
                return None
            if forget is not None and item != forget:
                return None
            store.pop(key, None)
            if save:
                # Recompare public sources hourly, even if the preferred one has not changed.
                store[key] = {**save, "until": now + (3600 if kind == "public" else 30 * 86400)}
            # Source hints must not evict any household control.
            keep = []
            for public in (False, True):
                entries = ((k, v) for k, v in store.items() if v["until"] > now and k.startswith("public:") == public)
                keep.extend(sorted(entries, key=lambda pair: pair[1]["until"])[-128:])
            atomic_write_private(path, json.dumps(dict(keep), sort_keys=True).encode())
    except (OSError, KeyError, ValueError, TypeError, RuntimeError):
        _LOG.warning("Verified control storage unavailable")
    return None


def lookup(turn, endpoint, name, *, live_catalog: bool = True):
    return native_text().learned_lookup(turn, endpoint, name, live_catalog)


def first_source(turn, name: str, catalog) -> tuple[ConversationActionCall, list] | None:
    return native_text().learned_source(turn, name, catalog)


def first_read_result(turn, receipt, name, *, prior=()):
    return native_text().learned_first(turn, (*prior, receipt), name)


def learn(turn, endpoint, receipts, name):
    if binding := native_text().learned_save(turn, receipts, name):
        intent, item = binding
        check_cancellation()
        _entry(turn, endpoint, intent, save=item)


def resolve_rows(turn, endpoint, call, rows):
    return native_text().learned_resolve(turn, endpoint, call, rows, False)


def invalidate(turn, endpoint, call):
    native_text().learned_resolve(turn, endpoint, call, None, True)


def is_read(call):
    return native_text().learned_read(call)


def missed(call):
    return ConversationActionReceipt(call, {
        "status": "unavailable", "action_admitted": False, "operation": call.arguments.get("operation"),
        "guidance": "Niets uitgevoerd. Controleer de huidige bron en kies nu een andere toegestane route "
                    "voor precies dezelfde opdracht. Vraag alleen bij een onduidelijk doel om verduidelijking.",
    })


def result(receipt):
    return native_text().learned_result(receipt)
