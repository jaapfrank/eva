"""Single source of truth for Home Assistant room synonyms, entity ranking, and stdlib LAN HTTP calls.

Shared across Core (`eva.providers.smart_home_fast_actions`), Stage/Realtime FastPath
(`eva.operations.appliance_fastpath`), and Appliance Setup (`eva.operations.appliance_setup`)
so room recognition, entity matching, and HA REST transport behave identically on every channel.
"""
from __future__ import annotations

import http.client
import importlib
import json
import re
import ssl
import threading
from typing import Any, Mapping
from urllib.parse import urlsplit

_HA_POOL_LOCK = threading.Lock()
_HA_POOLS: dict[str, Any] = {}


def _get_pooled_httpx_client(origin: str) -> Any | None:
    try:
        httpx_mod = importlib.import_module("httpx")
    except Exception:
        return None
    with _HA_POOL_LOCK:
        client = _HA_POOLS.get(origin)
        if client is None:
            if len(_HA_POOLS) >= 8:
                for old in _HA_POOLS.values():
                    try:
                        old.close()
                    except Exception:
                        pass
                _HA_POOLS.clear()
            client = httpx_mod.Client(
                base_url=origin,
                follow_redirects=False,
                trust_env=False,
                limits=httpx_mod.Limits(max_connections=12, max_keepalive_connections=6, keepalive_expiry=45.0),
            )
            _HA_POOLS[origin] = client
        return client

ROOM_SYNONYMS: dict[str, tuple[str, ...]] = {
    "woonkamer": ("woonkamer", "huiskamer", "beneden", "living", "zithoek", "pui", "stalamp", "ledsteip"),
    "keuken": ("keuken", "kookeiland", "eettafel"),
    "badkamer": ("badkamer", "douche", "bk1", "bk2", "bk3"),
    "kantoor": ("kantoor", "werkkamer", "bureau"),
    "lola": ("lola", "sk_lola", "slaapkamer_lola", "sk lola"),
    "slaapkamer": ("master", "slaapkamer", "mb"),
    "gang": ("gang", "hal", "achterdeur", "voordeur"),
    "buiten": ("buiten", "tuin", "overkapping", "schutting", "palmboom", "oprit"),
    "schuur": ("schuur", "berging", "garage"),
    "wc": ("wc", "toilet"),
}

ROOM_STOP_WORDS: frozenset[str] = frozenset(
    {
        "de",
        "het",
        "een",
        "in",
        "op",
        "van",
        "lamp",
        "lampen",
        "licht",
        "lichten",
        "verlichting",
        "temperatuur",
        "thermostaat",
        "kamer",
    }
)

_ALL_SCOPE_WORDS: frozenset[str] = frozenset({"alles", "alle", "huis", "thuis", "binnen", "overzicht", "all"})


def normalize_room_tokens(target: str | None) -> tuple[str, str, tuple[str, ...]]:
    """Return `(raw_needle, canonical_room, expanded_tokens)` for a Dutch room/device query."""
    raw = (target or "").strip().casefold()
    if not raw or raw in _ALL_SCOPE_WORDS:
        return "", "", ()
    words = [w for w in re.split(r"\W+", raw) if len(w) >= 2 and w not in ROOM_STOP_WORDS]
    expanded: list[str] = [raw, *words]
    canonical_room = raw
    for canonical, syns in ROOM_SYNONYMS.items():
        if raw == canonical or any(w in syns for w in words) or any(s in raw for s in syns):
            if canonical_room == raw:
                canonical_room = canonical
            expanded.extend(syns)
    return raw, canonical_room, tuple(dict.fromkeys(t for t in expanded if t))


def detect_room_in_text(text_lower: str) -> str:
    """Detect the first canonical household room mentioned in a lowercased Dutch utterance."""
    low = (text_lower or "").casefold()
    for room, syns in ROOM_SYNONYMS.items():
        if any(re.search(rf"\b{re.escape(s)}\b", low) for s in syns):
            return room
    return ""


def score_entity_match(
    row: Mapping[str, Any],
    raw_needle: str,
    tokens: tuple[str, ...],
    *,
    canonical_room: str = "",
) -> int:
    """Score how closely a Home Assistant entity state row matches a room/device query."""
    if not raw_needle and not canonical_room and not tokens:
        return 1
    eid = str(row.get("entity_id") or "").casefold()
    attrs = row.get("attributes") if isinstance(row.get("attributes"), Mapping) else {}
    friendly = str(attrs.get("friendly_name") or "").casefold()
    hay = f"{eid} {friendly}"
    if raw_needle and (eid == raw_needle or friendly == raw_needle):
        return 100
    if canonical_room and (eid == canonical_room or friendly == canonical_room):
        return 100
    if raw_needle and raw_needle in hay:
        return 60
    if canonical_room and canonical_room in hay:
        return 60
    return sum(1 for tok in tokens if tok in hay) * 15


def rank_ha_entities(
    states: list[dict[str, Any]],
    domain_prefix: str,
    target: str | None,
    *,
    exclude_unavailable: bool = False,
    exclude_unknown: bool = False,
    deprioritize_climate_home: bool = False,
) -> list[dict[str, Any]]:
    """Filter and rank Home Assistant state rows for a domain prefix and Dutch room/device query."""
    raw_needle, canonical_room, tokens = normalize_room_tokens(target)
    blocked_states: set[str] = set()
    if exclude_unavailable:
        blocked_states.add("unavailable")
    if exclude_unknown:
        blocked_states.add("unknown")

    scored: list[tuple[int, dict[str, Any]]] = []
    for row in states:
        eid = str(row.get("entity_id") or "")
        if not eid.startswith(domain_prefix):
            continue
        if blocked_states and str(row.get("state") or "") in blocked_states:
            continue
        score = score_entity_match(row, raw_needle, tokens, canonical_room=canonical_room)
        if score > 0:
            scored.append((score, row))

    if deprioritize_climate_home:
        scored.sort(key=lambda x: (-x[0], 1 if str(x[1].get("entity_id") or "") == "climate.home" else 0))
    else:
        scored.sort(key=lambda x: -x[0])
    return [row for _, row in scored]


def ha_ws_url(base_url: str) -> str:
    """Convert a Home Assistant HTTP/HTTPS base URL into its canonical `/api/websocket` URL."""
    parsed = urlsplit((base_url or "").strip().rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Ongeldige Home Assistant URL")
    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise ValueError("Ongeldige Home Assistant URL") from exc
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    host = parsed.hostname
    host_fmt = f"[{host}]" if ":" in host else host
    port = raw_port or (443 if parsed.scheme == "https" else 8123)
    base_path = parsed.path.rstrip("/")
    return f"{ws_scheme}://{host_fmt}:{port}{base_path}/api/websocket"


def ha_http_request(
    base_url: str,
    token: str,
    method: str,
    path: str,
    *,
    body: Any = None,
    timeout: float = 5.0,
    max_bytes: int = 2 * 1024 * 1024,
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Perform one keep-alive pooled HTTP/HTTPS request against a Home Assistant REST endpoint."""
    parsed = urlsplit((base_url or "").strip().rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return 0, {}, b""
    try:
        raw_port = parsed.port
    except ValueError:
        return 0, {}, b""
    scheme = parsed.scheme
    host = parsed.hostname
    is_https = scheme == "https"
    port = raw_port or (443 if is_https else 8123)
    base_path = parsed.path.rstrip("/")
    rel_path = path if path.startswith("/") else f"/{path}"
    full_path = f"{base_path}{rel_path}"

    headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    raw_body: bytes | None = None
    if isinstance(body, (bytes, bytearray)):
        raw_body = bytes(body)
    elif body is not None:
        payload_obj = dict(body) if isinstance(body, Mapping) else body
        raw_body = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update({str(k): str(v) for k, v in extra_headers.items()})

    host_fmt = f"[{host}]" if ":" in host else host
    origin = f"{scheme}://{host_fmt}:{port}"
    client = _get_pooled_httpx_client(origin)
    if client is not None:
        try:
            with client.stream(
                method.upper(),
                full_path,
                content=raw_body,
                headers=headers,
                timeout=timeout,
            ) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    remaining = max_bytes - len(buf)
                    if remaining <= 0:
                        break
                    buf.extend(chunk[:remaining])
                return int(resp.status_code), resp_headers, bytes(buf)
        except Exception:
            return 0, {}, b""

    conn = (
        http.client.HTTPSConnection(host, port=port, timeout=timeout)
        if is_https
        else http.client.HTTPConnection(host, port=port, timeout=timeout)
    )
    try:
        conn.request(method.upper(), full_path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        payload = resp.read(max_bytes)
        return resp.status, resp_headers, payload
    except (OSError, ssl.SSLError, http.client.HTTPException):
        return 0, {}, b""
    finally:
        conn.close()


__all__ = [
    "ROOM_STOP_WORDS",
    "ROOM_SYNONYMS",
    "detect_room_in_text",
    "ha_http_request",
    "ha_ws_url",
    "normalize_room_tokens",
    "rank_ha_entities",
    "score_entity_match",
]
