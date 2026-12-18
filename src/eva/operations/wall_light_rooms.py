"""Room membership for the wall. Only wall-safe light data leaves this module."""
from __future__ import annotations

import hashlib
import re
import threading
import time
from collections.abc import Mapping
from typing import Any

from eva.domain.lean_policy_gate import is_forbidden_ha_domain

_LIGHT = re.compile(r"light\.[a-z0-9_]+")
_CACHE_LOCK = threading.Lock()
_CACHE: tuple[str, float, dict[str, Any] | None] | None = None


def _registry(url: str, token: str) -> dict[str, Any]:
    from eva.providers.house_lights import registered_rooms
    return registered_rooms(url, token)


def room_registry(url: str, token: str, *, fresh: bool = False) -> dict[str, Any] | None:
    """Cache only labels and membership for display. Writes always re-resolve them."""
    global _CACHE
    key = hashlib.sha256((url + "\0" + token).encode()).hexdigest()
    with _CACHE_LOCK:
        if not fresh and _CACHE and _CACHE[0] == key and _CACHE[1] > time.monotonic():
            return _CACHE[2]
        try:
            registry = _registry(url, token)
        except Exception:
            # Offline registry: still show the read-only status, never guess a room.
            registry = None
        _CACHE = (key, time.monotonic() + (60 if registry else 15), registry)
        return registry


def project_rooms(states: list, registry: dict[str, Any] | None) -> list[dict[str, Any]]:
    """One stable tile per area, including rooms without installed lights."""
    areas = registry["areas"] if registry else {}
    members = registry["lights"] if registry else {}
    rooms: dict[str, list[dict[str, str]]] = {key: [] for key in areas}
    seen = set()
    for row in states:
        if not isinstance(row, Mapping):
            continue
        eid = row.get("entity_id")
        if not isinstance(eid, str) or not _LIGHT.fullmatch(eid) or is_forbidden_ha_domain(eid):
            continue
        if eid in seen:
            raise ValueError("Duplicate light in response")
        seen.add(eid)
        attrs = row.get("attributes")
        if not isinstance(attrs, Mapping):
            continue
        label = str(attrs.get("friendly_name") or eid)
        if ("entity_id" in attrs or attrs.get("is_hue_group") or eid == "light.all"
                or re.search(r"\bled[\s_-]*ring\b", (eid + " " + label).replace("_", " "), re.I)
                or registry and eid not in members):
            continue
        room = members.get(eid)
        state = row.get("state")
        rooms.setdefault(room if isinstance(room, str) and room in areas else "", []).append({
            "entity_id": eid, "label": label, "state": state if state in ("on", "off") else "unavailable",
        })
    result = []
    for key, lights in rooms.items():
        lights.sort(key=lambda lamp: (lamp["label"].casefold(), lamp["entity_id"]))
        # A stale display must not accidentally include a newly assigned lamp.
        binding = "\0".join([key, *sorted(lamp["entity_id"] for lamp in lights)])
        result.append({
            "room_key": hashlib.sha256(binding.encode()).hexdigest() if key else "",
            "label": areas.get(key, "Zonder kamer"), "lights": lights,
            "on": sum(lamp["state"] == "on" for lamp in lights),
            "offline": sum(lamp["state"] == "unavailable" for lamp in lights),
        })
    return sorted(result, key=lambda room: (not room["room_key"], room["label"].casefold()))
