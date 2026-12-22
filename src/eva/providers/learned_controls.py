"""Private index of verified source bindings. Neither answers nor commands are replayed."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from time import time
from typing import Any

from eva.application.cancellation import check_cancellation
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.application.direct_contact import current_utterance
from eva.data_paths import core_model_provider_dir
from eva.operations.installer_identity_storage import atomic_write_private, read_private_artifact
from eva.operations.installer_safety import owner_only_lock, require_owner_only_directory
from eva.providers.control_intent import control_intent
from eva.providers.house_lights import is_individual_light, light_request
from eva.providers.reading_intent import (
    localized_label, measurement_label, mentions_source, reading_intent, reading_subject, sensor_terms,
)

_PREFIX = "eva_saved_"
_LOG = logging.getLogger(__name__)
_READS = {"read_status", "read_climate", "read_local_fact"}
_DOMAINS = {"on": "light", "off": "light", "dim": "light", "volume": "media_player",
            "temperature": "climate", "pause": "media_player"}


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _intent(turn, *, fact=False):
    if (not os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY") or not turn.principal_id
            or turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
            or turn.principal_id == "guest-room-visitor" or turn.conversation_id.startswith("household:guest:")
            or any(getattr(turn, attr, None) is not None for attr in (
                "media_context", "media_context_sha256", "reply_context", "reply_context_sha256",
                "project_id", "observation_binding"))):
        return None
    text = current_utterance(turn.text)
    if not text or len(text) > 160 or light_request(text) is not None:
        return None
    if fact:
        from eva.providers.local_fact_route import question_key
        key = question_key(text)
        return ("fact", key, None) if key else None
    command = control_intent(text)
    if command:
        return command
    question = reading_intent(text)
    return ("read", question, None) if question else None


def _entry(turn, endpoint, intent, *, save=None, forget=None):
    kind, subject, _ = intent
    from eva.application.voice_origin import current_origin
    origin = None if kind == "public" else current_origin(turn)
    if origin and not origin.room:
        return None
    station = (origin.device, origin.room) if origin else ()
    key = _digest(["binding-v2", *station, turn.tenant_id, turn.installation_id, turn.principal_id,
                   turn.audience.kind, endpoint, kind, sorted(sensor_terms(reading_subject(subject))) if kind == "read" else subject])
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


def _arguments(intent, target, operation) -> dict[str, Any] | None:
    """Compile fresh arguments from this turn, never a stored setpoint."""
    if intent[0] == "fact":
        from eva.providers.local_fact_route import TARGETS
        if operation == "read_local_fact" and target in TARGETS:
            return {"operation": operation, "target": target}
        return None
    if not isinstance(target, str) or not re.fullmatch(r"[a-z_]+\.[a-z0-9_]{1,105}", target):
        return None
    kind, _, value = intent
    domain = target.partition(".")[0]
    if kind == "read":
        if ((operation == "read_climate" and domain in {"climate", "sensor"})
                or (operation == "read_status" and domain in {"light", "switch", "sensor", "binary_sensor"})):
            return {"operation": operation, "target": target}
        return None
    if kind == "percent":
        kind = {"light": "dim", "media_player": "volume"}.get(domain)
    if not kind or _DOMAINS.get(kind) != domain:
        return None
    if kind in {"on", "off"}:
        return {"operation": "control_lights", "target": target, "state": kind}
    if kind == "temperature":
        return {"operation": "set_climate", "target": target, "temperature_c": value}
    if kind == "dim":
        return ({"operation": "control_lights", "target": target, "state": "on", "brightness_pct": value}
                if value else None)
    if kind == "pause":
        return {"operation": "control_media", "target": target, "media_action": "pause"}
    return {"operation": "control_media", "target": target, "media_action": "volume_set", "volume_pct": value}


def _bound(turn, endpoint, name):
    intent = _intent(turn)
    item = _entry(turn, endpoint, intent) if intent else None
    if not item and (not intent or intent[0] == "read"):
        intent = _intent(turn, fact=True)
        item = _entry(turn, endpoint, intent) if intent else None
    if not intent or not item or not isinstance(item.get("label"), str):
        return None
    args = _arguments(intent, item.get("target"), item.get("operation"))
    if not args or args["operation"] != item.get("operation"):
        return None
    key = _digest([turn.message_id, item, args])[:32]
    return ConversationActionCall(_PREFIX + key, name, args), item, intent


def lookup(turn, endpoint, name, *, live_catalog: bool = True):
    from eva.application.voice_context import current_voice_context
    found = _bound(turn, endpoint, name)
    if not found:
        return None
    call, item, _ = found
    # Older bindings checked only one domain. Re-resolve the entire name
    # against both domains instead of hiding a newly added namesake.
    if (live_catalog and item["operation"] == "read_status" and item["target"].startswith(("light.", "switch."))
            and current_voice_context() is None and not turn.conversation_id.startswith(("household:", "telegram:-"))):
        return None
    return call


def first_source(turn, name: str, catalog) -> tuple[ConversationActionCall, list] | None:
    """Resolve an exact, current private observation without teaching from a guess."""
    from eva.application.voice_context import current_voice_context
    if current_voice_context() is not None or turn.conversation_id.startswith(("household:", "telegram:-")):
        return None
    if (fact := _intent(turn, fact=True)) and fact[1].endswith((":current", ":day")):
        kind, focus, _ = fact[1].split(":")
        target = kind if focus == "summary" else focus
        args = _arguments(fact, target, "read_local_fact")
        if args:
            return ConversationActionCall("eva_source_" + _digest([turn.message_id, args])[:32], name, args), []

    intent = _intent(turn)
    if not intent or intent[0] != "read" or not callable(catalog):
        return None
    words = sensor_terms(reading_subject(intent[1]))
    binary = intent[1].startswith("staat ") and intent[1].endswith((" aan", " uit"))
    if binary:
        words = words - {"aan", "uit"}
    if not words - {"temperatuur", "sensor"} or words & {"aan", "uit"}:
        return None
    rows = catalog(("light", "switch") if binary else "sensor", timeout=0.15)
    if not isinstance(rows, list):
        return None
    matches = []
    for row in rows:
        attrs = row.get("attributes") or {}
        label = attrs.get("friendly_name")
        if not isinstance(label, str):
            continue
        label = measurement_label(label, attrs.get("device_class"), attrs.get("unit_of_measurement"))
        if sensor_terms(set(re.findall(r"[^\W_]+", label.lower()))) == words:
            matches.append(row)
        elif not binary and (localized := localized_label(row, label, words)):
            matches.append({**row, "attributes": {**attrs, "friendly_name": localized}})
    if not matches and not binary and "temperatuur" in words:
        # A thermostat can report both a set point and a measurement. Only the
        # current measurement of a uniquely named zone is evidence for this read.
        zones = catalog("climate", timeout=0.15)
        if not isinstance(zones, list):
            return None
        matches = [z for z in zones if isinstance(label := z["attributes"].get("friendly_name"), str)
                   and set(re.findall(r"[^\W_]+", label.lower())) == words - {"temperatuur"}]
        if len(matches) != 1:
            return None
        zone = matches[0]
        attrs = zone["attributes"]
        target = zone.get("entity_id")
        args = _arguments(intent, target, "read_climate")
        if (not args or not target.startswith("climate.") or attrs.get("temperature_unit") != "°C"
                or zone.get("state") in (None, "", "unknown", "unavailable")
                or not re.fullmatch(r"-?\d{1,2}(?:\.\d+)?", str(attrs.get("current_temperature")))):
            return None
        key = _digest([turn.message_id, args, attrs["friendly_name"], attrs["temperature_unit"]])
        return ConversationActionCall("eva_source_live_" + key[:32], name, args), matches
    if binary and 2 <= len(matches) <= 12:
        # Keep every namesake, including unavailable devices. Never prefer the
        # first working device or turn a shared display name into a write target.
        label = matches[0]["attributes"]["friendly_name"]
        if not re.fullmatch(r"[\w -]{1,60}", label):
            return None
        for item in matches:
            entity, data = item["entity_id"], item["attributes"]
            if (not entity.startswith(("light.", "switch.")) or "entity_id" in data
                    or entity.startswith("light.") and not is_individual_light(entity, data)
                    or data["friendly_name"].lower() != label.lower()):
                return None
        args = {"operation": "read_status", "target": label}
        key = _digest([turn.message_id, args, sorted(item["entity_id"] for item in matches)])
        return ConversationActionCall("eva_source_live_multi_" + key[:32], name, args), matches
    if len(matches) != 1:
        return None
    row = matches[0]
    attrs = row["attributes"]
    unit = attrs.get("unit_of_measurement")
    target = row.get("entity_id")
    if binary:
        args = _arguments(intent, target, "read_status")
        if (not args or not target.startswith(("light.", "switch.")) or row["state"] not in ("on", "off")
                or "entity_id" in attrs or target.startswith("light.") and not is_individual_light(target, attrs)):
            return None
        key = _digest([turn.message_id, args, attrs["friendly_name"]])
        return ConversationActionCall("eva_source_live_" + key[:32], name, args), matches
    temperature = "temperatuur" in words
    if (not unit or not attrs.get("device_class") or row.get("state") in (None, "", "unknown", "unavailable")
            or temperature and (attrs.get("device_class") != "temperature" or str(unit).lower() != "°c")):
        return None
    args = _arguments(intent, target, "read_climate" if temperature else "read_status")
    if not args or not target.startswith("sensor."):
        return None
    key = _digest([turn.message_id, args, attrs["friendly_name"], unit, attrs["device_class"]])
    prefix = "eva_source_live_" if "measurement_name" in row and not temperature else "eva_source_"
    return ConversationActionCall(prefix + key[:32], name, args), matches


def _single(out):
    rows = []
    for key in ("entities", "climate_zones", "sensors", "outdoor_weather"):
        rows.extend(out.get(key, []))
    rows.extend(out[k] for k in ("climate", "media_player") if out.get(k))
    return rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else None


def _label(label, target):
    if not label or label.casefold() == target.casefold():
        label = target.partition(".")[2].replace("_", " ")
    return " ".join(label.split())


def _reply(args, row):
    name = _label(str(row.get("name") or ""), args["target"])
    if not re.fullmatch(r"[\w .()-]{1,80}", name):
        return None
    if args["operation"] == "read_climate":
        if args["target"].startswith("sensor.") and str(row.get("unit", "")).lower() != "°c":
            return None
        value = row.get("current_temperature_c") if args["target"].startswith("climate.") else row.get("state")
        if re.fullmatch(r"-?\d{1,2}(?:\.\d+)?", str(value)):
            name = measurement_label(name, row.get("device_class"), row.get("unit"))
            name = re.sub(r"(?i)\s+(?:sensor )?temperatuur$", "", name)
            return f"Bij {name} is het {str(value).replace('.', ',')} graden."
        return None
    if args["operation"] == "read_status" and args["target"].startswith("sensor."):
        value, unit = str(row.get("state")), row.get("unit")
        if (re.fullmatch(r"-?\d{1,12}(?:\.\d{1,8})?", value) and isinstance(unit, str)
                and re.fullmatch(r"[\w°%µ²³/·€-]{1,16}", unit)):
            return f"{name} is {value.replace('.', ',')} {unit}."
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


def _complete(out):
    return (out.get("status") == "verified" and out.get("completeness") == "complete"
            and not any(out.get(k) for k in ("sources_unavailable", "unavailable_count",
                                              "sources_not_checked_count", "truncated"))
            and out.get("matched_count", 1) == 1)


def _identity(label, target, unit, device_class):
    return _digest([label, unit, device_class] if target.startswith("sensor.") else [label])


def _unique_measurement(out, subject):
    """Match one exact, typed quantity even when the lookup returned related sensors."""
    if (out.get("operation") != "read_climate" or not _complete(out)
            or out.get("climate_zones") or out.get("outdoor_weather")):
        return None
    words = reading_subject(subject)
    if not words - {"temperatuur", "sensor"} or "temperatuur" not in words:
        return None
    matches = []
    for row in out.get("sensors", []):
        if not isinstance(row, dict):
            return None
        if row.get("device_class") != "temperature" or str(row.get("unit")).lower() != "°c":
            continue
        label = measurement_label(str(row.get("name", "")), row["device_class"], row["unit"])
        if sensor_terms(set(re.findall(r"[^\W_]+", label.lower()))) == sensor_terms(words):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def _catalog_before_read(index: ConversationActionReceipt, reading: ConversationActionReceipt) -> bool:
    """Only a successful, attested catalog read may precede a new read binding."""
    if index.call.name != "discover_tools" or not is_read(reading.call):
        return False
    from eva.application.outcome_learning import receipt_failures
    from eva.application.practice_skill import is_read_evidence
    from eva.application.tool_discovery import catalog_receipt

    proof = index.output.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    return (catalog_receipt(index) and index.output.get("durable") is True and isinstance(evidence, dict)
            and evidence.get("source") == "mcp_gateway_read" and is_read_evidence(evidence)
            and isinstance(observation := evidence.get("observation"), dict) and observation.get("ok") is True
            and observation == index.output.get("result")
            and not any(r.output.get("action_admitted") is False or r.output.get("external_state_verified") is False
                        or r.output.get("verification_conflict") or r.output.get("recoverable_read_error")
                        or receipt_failures(r) for r in (index, reading)))


def _verified_binding(turn, receipts, name):
    if not receipts:
        return
    receipt = receipts[-1]
    fact = receipt.call.arguments.get("operation") == "read_local_fact"
    if not (intent := _intent(turn, fact=fact)):
        return
    if (receipt.call.name != name or receipt.call.call_id.startswith(("eva_lights_", _PREFIX))
            or receipt.output.get("status") != "verified"):
        return
    if any(r.call.name != name or r.output.get("action_admitted") is not False for r in receipts[:-1]):
        if len(receipts) != 2 or not _catalog_before_read(receipts[0], receipt):
            return
    if fact:
        target = receipt.call.arguments.get("target")
        if _arguments(intent, target, "read_local_fact") and result(receipt):
            return intent, {"operation": "read_local_fact", "target": target, "label": _digest(target)}, result(receipt)
        return
    row = _single(receipt.output)
    if not row and intent[0] == "read" and receipt.call.arguments.get("operation") == "read_climate":
        row = _unique_measurement(receipt.output, intent[1])
    if not row:
        return
    args = {k: v for k, v in receipt.call.arguments.items() if v is not None}
    target = row.get("entity_id")
    op = args.get("operation")
    expected = _arguments(intent, target, op)
    if not isinstance(target, str) or not expected or not args.get("target"):
        return
    raw = str(row.get("name") or target)
    label = _label(raw, target)
    kind, subject, _ = intent
    if kind == "read":
        label = measurement_label(label, row.get("device_class"), row.get("unit"))
        terms = reading_subject(subject)
        same_sensor = (target.startswith("sensor.") and "temperatuur" in terms
                       and sensor_terms(set(re.findall(r"[^\W_]+", label.lower()))) == sensor_terms(terms))
        if (not _complete(receipt.output) or not (mentions_source(subject, label) or same_sensor)
                or args.get("domain") not in (None, target.partition(".")[0])):
            return
        args.pop("domain", None)
        words = terms
        extra = set() if same_sensor else words - set(re.findall(r"[^\W_]+", label.lower()))
        if not words:
            return
        if target.startswith(("light.", "switch.", "binary_sensor.")):
            if (not subject.startswith("staat ") or not subject.endswith((" aan", " uit"))
                    or extra - {"aan", "uit"}):
                return
        elif subject.startswith("staat ") or extra - {"temperatuur"}:
            return
        elif op == "read_climate":
            if "temperatuur" not in words:
                return
        elif "temperatuur" in words and str(row.get("unit")).lower() != "°c":
            return
    else:
        if re.sub(r"^(?:de|het) ", "", label.lower()) != subject:
            return
        if "temperature_c" in args and str(args["temperature_c"]) == str(expected.get("temperature_c")):
            args["temperature_c"] = expected["temperature_c"]
    args["target"] = target
    if expected != args or not (answer := _reply(expected, row)):
        return
    item = {"operation": op, "target": target, "label": _identity(raw, target, row.get("unit"), row.get("device_class"))}
    return intent, item, answer


def first_read_result(turn, receipt, name, *, prior=()):
    """Return one verified reading or explicitly account for every namesake."""
    if not prior and receipt.call.name == name and receipt.call.call_id.startswith("eva_source_live_multi_"):
        data, label = receipt.output, receipt.call.arguments.get("target")
        rows, unknown = data.get("entities", []), data.get("sources_unavailable", [])
        states = [r.get("state") for r in rows]
        if (not isinstance(label, str) or data.get("operation") != "read_status"
                or data.get("status") not in {"verified", "partial"} or not rows
                or not 2 <= len(rows) + len(unknown) == data.get("matched_count") <= 12
                or len(unknown) != data.get("unknown_count")
                or not all(str(r.get("name")).lower() == label.lower() for r in rows)
                or not all(str(n).lower() == label.lower() for n in unknown)
                or not all(state in ("on", "off") for state in states)):
            return None
        if len(unknown) == len(rows) == 1:
            state = "aan" if states[0] == "on" else "uit"
            return f"Ik zie {label} dubbel. Eén bron meldt {state}, de andere is onbereikbaar."
        parts = [f"{states.count(k)} {v}" for k, v in (("on", "aan"), ("off", "uit")) if k in states]
        if unknown:
            parts.append(f"{len(unknown)} onbereikbaar")
        return f"Ik zie {label} {len(rows) + len(unknown)} keer. " + ", ".join(parts) + "."
    if is_read(receipt.call) and (binding := _verified_binding(turn, (*prior, receipt), name)):
        return binding[2]
    return None


def learn(turn, endpoint, receipts, name):
    # A translated label or cross-domain name must be resolved afresh each turn.
    if receipts and receipts[-1].call.call_id.startswith("eva_source_live_"):
        return
    if binding := _verified_binding(turn, receipts, name):
        intent, item, _ = binding
        check_cancellation()
        _entry(turn, endpoint, intent, save=item)


def resolve_rows(turn, endpoint, call, rows):
    bound = _bound(turn, endpoint, call.name)
    if not bound or bound[0] != call:
        return []
    _, item, intent = bound
    target = item["target"]
    matching = []
    for row in rows:
        eid, attrs = row.get("entity_id"), row.get("attributes") or {}
        if not isinstance(attrs, dict) or not isinstance(eid, str):
            continue
        raw = str(attrs.get("friendly_name") or eid)
        if eid == target:
            if (_identity(raw, eid, attrs.get("unit_of_measurement"), attrs.get("device_class")) != item["label"]
                    or row.get("state") in (None, "", "unknown", "unavailable")
                    or (target.startswith("light.") and not is_individual_light(target, attrs))):
                break
            matching.append(row)
        elif (eid.partition(".")[0] == target.partition(".")[0]
              or (intent[0] == "percent" and eid.startswith(("light.", "media_player.")))
              or (eid.startswith(("light.", "switch.")) and (intent[0] in {"on", "off"}
                  or (intent[0] == "read" and target.startswith(("light.", "switch.")))))):
            label = _label(raw, eid)
            label = measurement_label(label, attrs.get("device_class"), attrs.get("unit_of_measurement"))
            duplicate = (eid.startswith("sensor.") and "temperatuur" in reading_subject(intent[1])
                         and sensor_terms(set(re.findall(r"[^\W_]+", label.lower()))) == sensor_terms(reading_subject(intent[1])))
            if ((intent[0] == "read" and (mentions_source(intent[1], label) or duplicate))
                    or (intent[0] != "read" and re.sub(r"^(?:de|het) ", "", label.lower()) == intent[1])):
                break
    else:
        if len(matching) == 1:
            return matching
    _entry(turn, endpoint, intent, forget=item)
    return []


def invalidate(turn, endpoint, call):
    bound = _bound(turn, endpoint, call.name)
    if bound and bound[0] == call:
        _entry(turn, endpoint, bound[2], forget=bound[1])


def is_read(call):
    return call.arguments.get("operation") in _READS


def missed(call):
    return ConversationActionReceipt(call, {
        "status": "unavailable", "action_admitted": False, "operation": call.arguments.get("operation"),
        "guidance": "Niets uitgevoerd. Controleer de huidige bron en kies nu een andere toegestane route "
                    "voor precies dezelfde opdracht. Vraag alleen bij een onduidelijk doel om verduidelijking.",
    })


def result(receipt):
    if is_read(receipt.call) and not _complete(receipt.output):
        return None
    if receipt.call.arguments.get("operation") == "read_local_fact":
        answer = receipt.output.get("answer")
        return answer if isinstance(answer, str) and answer.strip() else None
    if receipt.output.get("status") == "verified":
        row = _single(receipt.output)
        if isinstance(row, dict) and row.get("entity_id") == receipt.call.arguments.get("target"):
            return _reply(receipt.call.arguments, row)
    if receipt.output.get("status") == "effect_unconfirmed":
        return "Ik heb de nieuwe stand nog niet kunnen bevestigen."
    return None
