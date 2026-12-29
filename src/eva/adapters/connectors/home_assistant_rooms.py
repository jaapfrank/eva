"""Single source of truth for Home Assistant room synonyms, entity ranking, and stdlib LAN HTTP calls.

Shared across Core (`eva.providers.smart_home_fast_actions`), Stage/Realtime FastPath
(`eva.operations.appliance_fastpath`), and Appliance Setup (`eva.operations.appliance_setup`)
so room recognition, entity matching, and HA REST transport behave identically on every channel.
"""
from __future__ import annotations

import http.client
import importlib
import json
import ssl
import threading
from typing import Any, Mapping
from urllib.parse import urlsplit

from eva.adapters.local_tokenizer import native_text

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
    room, tokens = native_text().ha_query(raw, ROOM_SYNONYMS, ROOM_STOP_WORDS)
    return raw, room, tokens


def detect_room_in_text(text_lower: str) -> str:
    return native_text().ha_room((text_lower or "").casefold(), ROOM_SYNONYMS)


def score_entity_match(row: Mapping[str, Any], raw_needle: str, tokens: tuple[str, ...],
                       *, canonical_room: str = "") -> int:
    hits = native_text().ha_matches((row,), raw_needle, tokens, room=canonical_room)
    return hits[0][0] if hits else 0


class AmbiguousHomeTarget(ValueError):
    """Several entities match equally well for a single-target write."""


def rank_ha_entities(
    states: list[dict[str, Any]], domain_prefix: str, target: str | None, *,
    exclude_unavailable: bool = False, exclude_unknown: bool = False,
    deprioritize_climate_home: bool = False, unique: bool = False,
) -> list[dict[str, Any]]:
    raw, room, tokens = normalize_room_tokens(target)
    blocked = [state for state, skip in (("unavailable", exclude_unavailable), ("unknown", exclude_unknown)) if skip]
    hits = native_text().ha_matches(states, raw, tokens, room=room, prefix=domain_prefix,
                                    blocked=blocked, rank=True, home_last=deprioritize_climate_home, unique=unique)
    if hits is None:
        raise AmbiguousHomeTarget(target)
    return [row for _, row in hits]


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
