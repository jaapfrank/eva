"""One explicit lighting request, bound to ordinary lights and fresh state.

This resolver selects no switches, grouped devices, configuration lights or
hidden helpers. The caller still owns the original audience and effect grant.
"""
from __future__ import annotations

import hashlib
import re
import time
from typing import Any, NamedTuple
from urllib.error import HTTPError

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationConflict
from eva.application.direct_contact import current_utterance
from eva.domain.lean_policy_gate import is_forbidden_ha_domain


ALL_LIGHTS = "alle lampen"
_OPENING = frozenset(("eva", "hey", "hè", "hé", "hoi", "hallo", "ja", "goed", "top", "prima",
                     "mooi", "dank", "dankje", "dankjewel", "bedankt", "wel", "uh", "eh",
                     "uhm", "ehm", "ok", "oke", "oké", "nou", "en", "dan", "graag", "alsjeblieft"))
_NOUN = (r"(?:alle(?: de)? (?:lampen|lichten|verlichting)|"
         r"(?:(?:de )?(?:lampen|lichten|verlichting)|het licht) (?:overal|in (?:het |heel |het hele )?huis))")
_FILL = r"(?:(?:nu|dan|even|graag|eens|maar|alsjeblieft|ook|nog|toch|voor me) )*"
_AT_HOME = r"(?: (?:in (?:het |heel |het hele )?huis|overal|thuis))?"
_COMMAND = re.compile(
    rf"(?:(?:zet|doe|schakel) {_FILL}{_NOUN}{_AT_HOME} {_FILL}(?P<imperative>aan|uit)"
    rf"|(?:wil|wilt|kun|kan|zou) (?:je|jij|u) {_FILL}{_NOUN}{_AT_HOME} {_FILL}(?P<modal>aan|uit)"
    rf"(?: ?(?:doen|zetten)|schakelen)"
    rf"|{_NOUN}{_AT_HOME} (?P<brief>aan|uit))"
)
_GOODNIGHT = re.compile(r" (?:want |omdat )?(?:(?:ik|we|wij) (?:ga|gaan)(?: nu)? (?:slapen|naar bed)|"
                        r"(?:ik|we|wij) (?:naar bed|slapen) (?:ga|gaan)|welterusten|slaap lekker)$")

_BEDTIME_OPENING = re.compile(
    r"(?:(?:welterusten|slaap lekker|truste|trusten)(?: eva)? (?:en )?)?"
    r"(?P<plan>(?:ik ga|we gaan|wij gaan) (?:nu )?(?:slapen|naar bed) (?:en )?)?"
    r"(?=(?:wil|wilt|kun|kan|zou|zet|doe|schakel) )"
)


class LightRequest(NamedTuple):
    state: str
    bedtime: bool
    room: str


_ROOM = re.compile(r"\b(?:alle |de |het )?(?:lampen|lichten|verlichting|licht) (?:in|op|van) "
                   r"(?:(?:de|het) )?([a-zà-ÿ][a-zà-ÿ0-9_-]*) (?=aan|uit)")


def light_request(text: str) -> LightRequest | None:
    """Consume the entire current utterance. Do not mine examples or history for commands."""
    fresh = current_utterance(text)
    if not fresh or len(fresh) > 280 or re.search(r'[^\w\s,.!?À-ÿ]', fresh):
        return None
    clause = " ".join(re.sub(r"[!.,]+", " ", fresh.casefold()).split())
    if "?" in clause and (not clause.endswith("?") or clause.count("?") != 1):
        return None
    clause = clause.removesuffix("?").strip()
    clause = re.sub(r"\bdank je(?: wel)?\b", "bedankt", clause)
    words = clause.split()
    while words and words[0] in _OPENING:
        words.pop(0)
    clause = " ".join(words)
    clause = re.sub(r" (?:alsjeblieft|alstublieft|graag|bedankt|dank je(?: wel)?|wat rustiger|rustig aan)$", "", clause)
    opening = _BEDTIME_OPENING.match(clause)
    if opening and opening.end():
        clause = clause[opening.end():]
        # "Ik ga naar bed en schakel alles uit" can describe the speaker's own plan.
        if (opening["plan"] and clause.startswith(("zet ", "doe ", "schakel "))
                and not re.search(r"[.!]\s*(?:zet|doe|schakel)\s", fresh, re.I)):
            return None
    bedtime = _GOODNIGHT.search(clause)
    if bedtime:
        clause = clause[:bedtime.start()]
    # An explicit area is resolved by its full registry label, never fuzzy matching.
    room = ""
    scoped = _ROOM.search(clause)
    if scoped and scoped[1] not in {"huis", "thuis"}:
        room = scoped[1]
        clause = clause[:scoped.start()] + ALL_LIGHTS + " " + clause[scoped.end():]
    match = _COMMAND.fullmatch(clause)
    if not match or ("?" in fresh and not match["modal"]):
        return None
    direction = match["imperative"] or match["modal"] or match["brief"]
    return LightRequest("off" if direction == "uit" else "on", bool(bedtime or (opening and opening.end())), room)


def light_call(turn, name: str) -> ConversationActionCall | None:
    if (turn.audience.kind not in ("private_person", "household")
            or any(getattr(turn, key, None) is not None for key in
                   ("media_context", "reply_context", "project_id", "observation_binding"))
            or turn.conversation_id.startswith("household:guest:")):
        return None
    request = light_request(turn.text)
    if request is None:
        return None
    digest = hashlib.sha256((turn.message_id + "\n" + turn.text).encode()).hexdigest()[:32]
    return ConversationActionCall("eva_lights_" + digest, name, {
        "operation": "control_lights", "target": request.room or ALL_LIGHTS, "state": request.state,
    })


def registered_rooms(url: str, token: str) -> dict[str, Any]:
    from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter

    admin = HomeAssistantAdminAdapter(base_url=url, token=token)
    deadline = time.monotonic() + 2.5
    with admin._session(deadline=deadline) as socket:
        areas, devices, entities = (
            admin._command(socket, index, "config/" + name + "_registry/list", deadline=deadline)
            for index, name in enumerate(("area", "device", "entity"), 1)
        )
    if not isinstance(areas, list) or not isinstance(devices, list) or not isinstance(entities, list):
        raise ValueError("Invalid wall registry")
    labels = {row["area_id"]: row["name"] for row in areas if row.get("area_id") and row.get("name")}
    parent = {row["id"]: row.get("area_id") for row in devices}
    lights = {}
    for row in entities:
        eid = row["entity_id"]
        if not re.fullmatch(r"light\.[a-z0-9_]+", eid) or is_forbidden_ha_domain(eid) or row.get("disabled_by") or row.get("hidden_by") or row.get("entity_category"):
            continue
        if row.get("platform") in ("group", "light_group") or row.get("translation_key") == "led_ring" or "led_ring" in eid:
            continue
        lights[eid] = row.get("area_id") or parent.get(row.get("device_id"))
    return {"areas": labels, "lights": lights}


def ordinary_lights(endpoint, token, room=""):
    registry = registered_rooms(endpoint, token)
    if not room:
        return set(registry["lights"])
    matches = [key for key, name in registry["areas"].items() if name.strip().casefold() == room]
    if len(matches) != 1:
        return set()
    return {key for key, area in registry["lights"].items() if area == matches[0]}


def is_individual_light(key, attrs) -> bool:
    """Shared by the registry path and legacy named-device or dimming requests."""
    return (isinstance(attrs, dict) and "entity_id" not in attrs and not attrs.get("is_hue_group")
            and key != "light.all" and "led_ring" not in key
            and not re.search(r"\bled[\s_-]*ring\b", str(attrs.get("friendly_name") or ""), re.I))


def _individual(rows, allowed):
    selected = {}
    for row in rows:
        key = row.get("entity_id")
        if key not in allowed:
            continue
        if key in selected:
            raise ValueError("Duplicate light in response")
        if not is_individual_light(key, row.get("attributes", {})):
            continue
        selected[key] = row.get("state")
    return selected


def change_lights(call, registered, states, send, refresh, single):
    """Apply one idempotent on/off request. A lost response only leads to reads."""
    wanted = call.arguments["state"]
    before = _individual(states, registered)
    available = {key for key, value in before.items() if value in ("on", "off")}
    missing = len(registered.difference(row.get("entity_id") for row in states))
    unknown = len(before) - len(available) + missing
    change = sorted(key for key in available if before[key] != wanted)
    if not available or len(change) > 256 or wanted not in ("off", "on"):
        from eva.providers.learned_controls import missed
        return missed(call)
    checked = set(available)
    if change:
        check_cancellation()
        try:
            send(change, wanted)
        except (WorkInterrupted, ConversationConflict):
            raise
        except Exception as exc:
            if isinstance(exc, HTTPError) and exc.code in (401, 403):
                return ConversationActionReceipt(call, {"status": "authentication_failed"})
        checked.clear()
        for attempt in range(2):
            check_cancellation()
            if attempt:
                time.sleep(.12)
                check_cancellation()
            try:
                pending = sorted(available - checked)
                if attempt and len(pending) <= 3:
                    rows = []
                    for key in pending:
                        check_cancellation()
                        row = single(key)
                        if row and row.get("entity_id") == key:
                            rows.append(row)
                else:
                    rows = refresh()
                    checked.clear()
                    pending = sorted(available)
                current = _individual(rows, available)
                checked.update(key for key in pending if current.get(key) == wanted)
            except (WorkInterrupted, ConversationConflict):
                raise
            except Exception as exc:
                if isinstance(exc, HTTPError) and exc.code in (401, 403):
                    break
            if checked == available:
                break
    complete = checked == available and unknown == 0
    return ConversationActionReceipt(call, {
        "status": "verified" if complete else "partial" if checked else "effect_unconfirmed",
        "operation": "control_lights", "requested_state": wanted, "reachable": len(available),
        "confirmed": len(checked), "unconfirmed": len(available - checked), "unavailable": unknown,
        "change_count": len(change), "external_state_verified": complete,
    })


def light_reply(turn, receipt) -> str:
    out = receipt.output
    state = "uit" if receipt.call.arguments["state"] == "off" else "aan"
    request = light_request(turn.text)
    where = f" in de {request.room}" if request and request.room else ""
    count = out.get("confirmed", 0)
    if not isinstance(count, int) or count <= 0:
        if out.get("status") == "authentication_failed":
            return "De koppeling met de lampen weigert toegang. Ik heb geen bevestiging."
        if out.get("status") == "effect_unconfirmed":
            return "Ik heb de opdracht verstuurd, maar de nieuwe stand is nog niet bevestigd."
        if where:
            return f"Ik vind geen bereikbare lampen{where}. Ik heb niets geschakeld."
        return "Ik krijg de lampen nu niet in beeld. Ik heb niets geschakeld."
    if out.get("unconfirmed"):
        return f"Bij {count} lampen is de stand {state} bevestigd. De rest is nog onzeker."
    if out.get("unavailable"):
        text = f"Alle bereikbare lampen{where} zijn {state}. Een deel is offline."
    elif out.get("change_count") == 0:
        text = f"Alle lampen{where} waren al {state}."
    else:
        text = f"Alle lampen{where} zijn {state}."
    return text + (" Slaap lekker." if request and request.bedtime and state == "uit" else "")
