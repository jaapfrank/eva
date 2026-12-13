"""Private, bounded lookup of verified single-device requests. No stored answers."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from time import time

from eva.application.cancellation import check_cancellation
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.application.direct_contact import current_utterance
from eva.data_paths import core_model_provider_dir
from eva.operations.installer_identity_storage import atomic_write_private, read_private_artifact
from eva.operations.installer_safety import owner_only_lock, require_owner_only_directory
from eva.providers.house_lights import is_individual_light, light_request

_PREFIX = "eva_saved_"
_LOG = logging.getLogger(__name__)
_EXCLUDE = re.compile(
    r"\b(?:niet|geen|nooit|straks|later|daar|hem|dat|dit|die|deze|hetzelfde|vorige|daarna|als|"
    r"zodra|tenzij|om|na|over|morgen|vanavond|behalve|maar|en|of|herinner|wanneer|iedere|elke|"
    r"alles|alle|allemaal|overal|meer|minder|terug|weer|tot|voor|dan|volgende|vandaag|ik|wij|nooit|zonder|tenzij|nadat|voordat|anders|alleen|soms|tegelijk)\b")
_START = re.compile(r"^(?:(?:hé |hey )?eva )?(?:(?:wil|kun|kan|zou) je (?:even )?|zet |doe |schakel |dim |pauzeer )")
_QUESTION = re.compile(r"^(?:hoe (?:warm|koud)|hoeveel graden|staat|is |brandt |wat is de temperatuur)")
_DOMAINS = {"control_lights": "light", "set_climate": "climate", "control_media": "media_player"}


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _phrase(turn):
    if (turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
            or turn.conversation_id.startswith("household:guest:") or any(getattr(turn, attr, None) is not None
            for attr in ("media_context", "reply_context", "project_id", "observation_binding"))):
        return ""
    raw = current_utterance(turn.text).casefold()
    if "?" in raw and not (re.match(r"^(?:(?:hé |hey )?eva )?(?:wil|kun|kan|zou) je ", raw)
                           or _QUESTION.match(raw)):
        return ""
    text = " ".join(raw.split()).rstrip("!.?")
    if (not 6 <= len(text) <= 144 or _EXCLUDE.search(text)
            or not re.fullmatch(r"[\w %°-]+", text) or not (_START.match(text) or _QUESTION.match(text))):
        return ""
    return text


def _safe(text, args):
    if not text or not isinstance(args, dict):
        return False
    op, target = args.get("operation"), args.get("target")
    if not isinstance(op, str) or not isinstance(target, str) or not re.fullmatch(
            r"(?:light|climate|media_player|sensor)\.[a-z0-9_]{1,105}", target):
        return False
    domain = target.split(".")[0]
    fields = set(args) - {"operation", "target"}
    if op in ("read_status", "read_climate"):
        return (not fields and bool(_QUESTION.match(text))
                and (domain in ("climate", "sensor") and bool(re.search(r"\b(?:warm|koud|graden|temperatuur)\b", text))
                     if op == "read_climate" else domain == "light" and text.endswith((" aan", " uit"))))
    if not _START.match(text) or _DOMAINS.get(op) != domain:
        return False
    if op == "control_lights" and fields == {"state"}:
        word = {"on": "aan", "off": "uit"}.get(args["state"]) if isinstance(args["state"], str) else None
        return bool(word and re.search(rf"\b{word}(?: ?(?:doen|zetten|schakelen))?$", text)
                    and len(re.findall(r"\b(?:aan|uit)(?:doen|zetten|schakelen)?\b", text)) == 1)
    if op == "set_climate" and fields == {"temperature_c"}:
        return (str(args["temperature_c"]) in {str(n) for n in range(10, 27)}
                and bool(re.search(rf"\b{args['temperature_c']} ?(?:graden|°c)$", text)))
    dim = op == "control_lights" and fields == {"state", "brightness_pct"} and args.get("state") == "on"
    volume = op == "control_media" and fields == {"media_action", "volume_pct"} and args.get("media_action") == "volume_set"
    level = args.get("brightness_pct" if dim else "volume_pct")
    if (dim or volume) and type(level) is int and 0 <= level <= 100:
        return bool(re.search(rf"\b{level} ?(?:%|procent)$", text))
    return (op == "control_media" and fields == {"media_action"} and args.get("media_action") == "pause"
            and bool(re.search(r"\bpauze(?:er|ren)?\b", text)))


def _entry(turn, endpoint, *, save=None, forget=False):
    if not os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY") or not (text := _phrase(turn)):
        return None
    key = _digest([turn.tenant_id, turn.installation_id, turn.principal_id, turn.audience.kind, endpoint, text])
    directory = core_model_provider_dir()
    path = directory / "verified-controls-v1.json"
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
            if save is None and not forget:
                item = store.get(key)
                if (isinstance(item, dict) and item["until"] > time() and _safe(text, item.get("args"))
                        and isinstance(item["label"], str)):
                    return item
                return None
            store.pop(key, None)
            if save:
                store[key] = {**save, "until": int(time()) + 30 * 86400}
            keep = sorted(store.items(), key=lambda pair: pair[1]["until"])[-128:]
            atomic_write_private(path, json.dumps(dict(keep), sort_keys=True).encode())
    except (OSError, KeyError, ValueError, TypeError, RuntimeError):
        _LOG.warning("Verified control storage unavailable")
    return None


def lookup(turn, endpoint, name):
    item = _entry(turn, endpoint)
    if item is None:
        return None
    return ConversationActionCall(_PREFIX + _digest([turn.message_id, item])[:32], name, item["args"])


def _single(out):
    for key in ("entities", "climate_zones", "sensors"):
        if isinstance(out.get(key), list) and len(out[key]) == 1:
            return out[key][0]
    return out.get("climate") or out.get("media_player")


def _reply(args, row):
    name = " ".join(str(row.get("name", "")).split())[:60]
    if not name or not re.fullmatch(r"[\w .()-]+", name):
        return None
    if args["operation"] == "read_climate":
        if args["target"].startswith("sensor.") and str(row.get("unit", "")).lower() != "°c":
            return None
        value = row.get("current_temperature_c") or row.get("state")
        if re.fullmatch(r"-?\d{1,2}(?:\.\d+)?", str(value)):
            return f"Bij {name} is het {str(value).replace('.', ',')} graden."
        return None
    if "temperature_c" in args:
        return f"{name} staat op {args['temperature_c']} graden."
    if args.get("media_action") == "pause":
        return f"{name} staat op pauze."
    for k in ("brightness_pct", "volume_pct"):
        if k in args:
            return f"{name} staat op {args[k]} procent."
    state = {"off": "uit", "on": "aan"}.get(row.get("state"))
    return f"{name} staat {state}." if state else None


def learn(turn, endpoint, receipts, name):
    if not receipts or not os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY"):
        return
    receipt = receipts[-1]
    if (receipt.call.name != name or receipt.call.call_id.startswith(("eva_lights_", _PREFIX))
            or receipt.output.get("status") != "verified" or
            any(r.call.name != name or (r.output.get("action_admitted") is not False and
                r.output.get("status") not in ("ambiguous_target", "target_not_found") and
                r.call.arguments.get("operation") not in ("read_status", "read_climate")) for r in receipts[:-1])):
        return
    text = _phrase(turn)
    row = _single(receipt.output)
    if not text or not isinstance(row, dict) or light_request(turn.text) is not None:
        return
    args = {k: v for k, v in receipt.call.arguments.items() if v is not None}
    target = row.get("entity_id")
    label = str(row.get("name") or target)
    if not isinstance(target, str) or not re.fullmatch(r"[\w .()-]{2,80}", label):
        return
    # Require the verified target itself to be named, never a contextual pronoun.
    words = " ".join(label.casefold().replace("_", " ").split())
    if not re.search(rf"(?<!\w){re.escape(words)}(?!\w)", text):
        return
    if args.get("operation") == "read_status":
        if receipt.output.get("matched_count") != 1 or args.get("domain") not in (None, "light"):
            return
        args.pop("domain", None)
        args.pop("state", None)
    if args.get("operation") == "read_climate" and sum(
            len(receipt.output.get(k, [])) for k in ("climate_zones", "sensors", "outdoor_weather")) != 1:
        return
    args["target"] = target
    if _safe(text, args) and _reply(args, row):
        check_cancellation()
        _entry(turn, endpoint, save={"args": args, "label": _digest(label)})


def resolve_rows(turn, endpoint, call, rows):
    item = _entry(turn, endpoint)
    if (item is None or call.arguments != item["args"]
            or call.call_id != _PREFIX + _digest([turn.message_id, item])[:32]):
        return []
    target = item["args"]["target"]
    matching = [r for r in rows if r.get("entity_id") == target]
    if len(matching) == 1:
        row = matching[0]
        attrs = row.get("attributes") or {}
        if (isinstance(attrs, dict) and _digest(str(attrs.get("friendly_name") or target)) == item["label"]
                and row.get("state") not in (None, "unknown", "unavailable")
                and (not target.startswith("light.") or is_individual_light(target, attrs))):
            return matching
    _entry(turn, endpoint, forget=True)
    return []


def missed(call):
    return ConversationActionReceipt(call, {
        "status": "unavailable", "action_admitted": False, "operation": call.arguments.get("operation"),
        "guidance": "Niets uitgevoerd. Controleer de huidige bron en kies nu een andere toegestane route "
                    "voor precies dezelfde opdracht. Vraag alleen bij een onduidelijk doel om verduidelijking.",
    })


def result(receipt):
    if receipt.output.get("status") == "verified":
        row = _single(receipt.output)
        if isinstance(row, dict) and row.get("entity_id") == receipt.call.arguments.get("target"):
            return _reply(receipt.call.arguments, row)
    if receipt.output.get("status") == "effect_unconfirmed":
        return "Ik heb de nieuwe stand nog niet kunnen bevestigen."
    return None
