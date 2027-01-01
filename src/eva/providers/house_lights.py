"""One explicit lighting request, bound to ordinary lights and fresh state.

This resolver selects no switches, grouped devices, configuration lights or
hidden helpers. The caller still owns the original audience and effect grant.
"""
from __future__ import annotations

import re
import time
from typing import Any, NamedTuple
from urllib.error import HTTPError

from eva.adapters.local_tokenizer import native_text
from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationConflict
from eva.application.task_runtime import engine
from eva.domain.lean_policy_gate import is_forbidden_ha_domain


ALL_LIGHTS = "alle lampen"


class LightRequest(NamedTuple):
    state: str
    bedtime: bool
    room: str


def light_request(text: str) -> LightRequest | None:
    request = native_text().voice_light_request(text)
    return LightRequest(*request) if request is not None else None


def light_call(turn, name: str) -> ConversationActionCall | None:
    return engine().ha_light_call(turn, name)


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
    return engine().ha_light_scope(registered_rooms(endpoint, token), room)


def is_individual_light(key, attrs) -> bool:
    return engine().ha_individual_light(key, attrs)


def change_lights(call, registered, states, send, refresh, single):
    """Apply one idempotent on/off request. A lost response only leads to reads."""
    wanted = call.arguments["state"]
    select = engine().ha_light_selection
    available, change, unknown = select(states, registered, wanted)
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
                current, different, _ = select(rows, available, wanted)
                checked.update(current.difference(different))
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
    return engine().ha_light_reply(turn, receipt)
