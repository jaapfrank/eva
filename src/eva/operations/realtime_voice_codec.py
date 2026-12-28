"""Transport bindings for the native realtime voice codec."""

from __future__ import annotations

from importlib import import_module
import json
from typing import Any, Mapping
import xml.etree.ElementTree as ET

from eva.operations.spoken_continuation import Superseded


def _voice_backend() -> Any:
    try:
        native = import_module("eva_text_rs")
    except ModuleNotFoundError as error:
        if error.name != "eva_text_rs":
            raise
        return None
    if getattr(native, "VOICE_VERSION", None) is None:
        return None
    if native.INTERFACE_VERSION != 1 or native.VOICE_VERSION != 1 or not all(
        callable(getattr(native, name, None))
        for name in ("voice_request", "voice_created", "voice_completion")
    ):
        raise ImportError("Incompatible Eva realtime voice codec")
    return native


_native = _voice_backend()


def require_native() -> Any:
    """Installation tools may import the bridge before its extension is installed."""
    if _native is None:
        raise RuntimeError("The Eva realtime voice codec requires eva_text_rs with VOICE_VERSION=1")
    return _native


def _unframe(raw: str) -> str | None:
    """A transcript flush cancels speech. Malformed input stays an empty request."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return ""
    if root.findtext("source", "").strip() == "transcript_tail_flush":
        return None
    return (root.findtext("input") or "").strip()


def _normalize_wire(raw: bytes) -> bytes:
    """Repair UTF-8, duplicate JSON keys and non-string legacy fields."""
    body = json.loads(raw.decode("utf-8", errors="replace"))
    items = body.get("input") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return b'{"input":[]}'
    for item in items:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("role"), (bool, float, int)):
            item["role"] = None
        parts = item.get("content")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict):
                for key in ("text", "transcript"):
                    if key in part and not isinstance(part[key], str):
                        part[key] = str(part[key] or "")
    return json.dumps({"input": items}).encode()


def request(raw: bytes) -> tuple[str, bool]:
    decode = require_native().voice_request
    result = decode(raw, _unframe)
    if result is None:
        # Rust still selects the turn and history for nonstandard envelopes.
        result = decode(_normalize_wire(raw), _unframe)
        if result is None:
            raise ValueError("Invalid realtime voice envelope")
    text, framed = result
    return (Superseded() if text is None else text), framed


def delegation_request(body: Mapping[str, Any]) -> tuple[str, bool]:
    """Route in-process callers through the same codec as incoming HTTP requests."""
    return request(json.dumps({"input": body.get("input")}, default=dict).encode())


def created(req_id: str) -> bytes:
    return require_native().voice_created(req_id)


def completion(reply_text: str, req_id: str, *, start_seq: int = 1) -> bytes:
    native = require_native()
    # A nonempty reply emits six consecutive signed 64-bit sequence numbers.
    if reply_text and start_seq > 2**63 - 6:
        raise OverflowError("Realtime voice sequence exceeds the native range")
    return native.voice_completion(reply_text, req_id, start_seq)
