"""Verify a requested effect using a second read path, never a repeated write."""

from typing import Any
from urllib.error import HTTPError

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationActionReceipt, ConversationConflict


def _near(value, expected, tolerance):
    return type(value) in (float, int) and abs(value - expected) <= tolerance


def _changed_time(old, new):
    from datetime import datetime
    if not new or new in ("unknown", "unavailable") or new == old:
        return False
    try:
        current = datetime.fromisoformat(new)
        return current.tzinfo is not None and (not old or old == "unknown" or current > datetime.fromisoformat(old))
    except (ValueError, TypeError):
        return False


def _matches(before, after, service, body):
    state = after.get("state")
    if not state or state in ("unknown", "unavailable"):
        return False
    attrs = after.get("attributes") or {}
    was = before.get("state")
    previous = before.get("attributes") or {}
    domain = before["entity_id"].partition(".")[0]
    if domain == "scene":
        return _changed_time(was, state)
    if domain == "automation" and service == "trigger":
        return _changed_time(previous.get("last_triggered"), attrs.get("last_triggered"))
    if domain == "climate":
        return (("hvac_mode" not in body or state == body["hvac_mode"])
                and ("temperature" not in body or _near(attrs.get("temperature"), body["temperature"], .01)))
    if domain == "media_player":
        if service == "volume_set":
            return _near(attrs.get("volume_level"), body["volume_level"], .01)
        if service == "turn_on":
            return state in ("on", "playing", "paused", "idle", "buffering")
        return state == {"media_play": "playing", "media_pause": "paused",
                         "media_stop": "idle", "turn_off": "off"}.get(service)
    desired = {"turn_on": "on", "turn_off": "off",
               "toggle": {"off": "on", "on": "off"}.get(was)}.get(service)
    if state != desired:
        return False
    if "brightness_pct" in body and not _near(attrs.get("brightness"), body["brightness_pct"] * 2.55, 2.55):
        return False
    if "color_temp_kelvin" in body and not _near(attrs.get("color_temp_kelvin"), body["color_temp_kelvin"], 25):
        return False
    return "rgb_color" not in body or attrs.get("rgb_color") == body["rgb_color"]


def _read(provider, ids, *, bulk):
    if bulk:
        try:
            rows = provider._fetch_states()
        except (OSError, ValueError, RuntimeError) as exc:
            if isinstance(exc, (WorkInterrupted, ConversationConflict)) or isinstance(exc, HTTPError) and exc.code in (401, 403):
                raise
            return {}
        return {r["entity_id"]: r for r in rows if r.get("entity_id") in ids}
    rows = {}
    for key in ids:
        check_cancellation()
        row = provider._fetch_entity_state(key)
        if row and row.get("entity_id") == key:
            rows[key] = row
    return rows


def verify_changes(provider, call, targets, commands, summary, field, **extra):
    """Use fresh evidence for every selected entity. Preserve uncertainty across the reply guard."""
    op = call.arguments["operation"]
    before = {row["entity_id"]: row for row in targets}
    expected: dict[str, tuple[str, dict[str, Any]]] = {}
    for path, body in commands:
        ids = body["entity_id"]
        for key in ([ids] if isinstance(ids, str) else ids):
            expected[key] = (path.rsplit("/", 1)[-1], {**expected.get(key, ("", {}))[1], **body})
    if not before or len(before) != len(targets) or set(expected) != set(before):
        raise ConversationConflict("The requested effect has no unambiguous target set")
    # A transport failure can come after the change. Inspect state instead of resending.
    for path, body in commands:
        check_cancellation()
        try:
            provider._ha_request("POST", path, body)
        except (WorkInterrupted, ConversationConflict):
            raise
        except Exception as exc:
            if isinstance(exc, HTTPError) and exc.code in (401, 403):
                return unconfirmed(call, op, len(before))
            break
    ids = tuple(before)
    checked = {}
    try:
        for bulk in (len(ids) > 1, len(ids) == 1):
            check_cancellation()
            remaining = tuple(key for key in ids if key not in checked)
            fresh = _read(provider, remaining, bulk=bulk)
            for key in remaining:
                row = fresh.get(key)
                if (row and isinstance(row.get("attributes", {}), dict)
                        and _matches(before[key], row, *expected[key])):
                    checked[key] = row
            if len(checked) == len(ids):
                values = [summary(checked[key]) for key in ids]
                return ConversationActionReceipt(call, {
                    "status": "verified", "operation": op,
                    field: values if field == "entities" else values[0], **extra,
                })
    except (WorkInterrupted, ConversationConflict):
        raise
    except Exception:
        # A malformed or denied read after dispatch is not a pre-dispatch failure.
        return unconfirmed(call, op, len(ids))
    return unconfirmed(call, op, len(ids))


def unconfirmed(call, operation, total):
    return ConversationActionReceipt(call, {
        "status": "effect_unconfirmed", "operation": operation, "targets": total,
        "external_state_verified": False,
        "guidance": "Het resultaat is na controle niet bevestigd. Herhaal de wijziging niet.",
    })
