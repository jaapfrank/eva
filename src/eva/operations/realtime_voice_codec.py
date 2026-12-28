"""Realtime voice bridge codec with a source-only fallback."""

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
    if native.INTERFACE_VERSION != 1 or native.VOICE_VERSION != 1:
        raise ImportError("Incompatible Eva realtime voice codec")
    return native


_native = _voice_backend()


def _unframe(raw: str) -> str | None:
    """A transcript flush cancels speech. Malformed input stays an empty request."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return ""
    if root.findtext("source", "").strip() == "transcript_tail_flush":
        return None
    return (root.findtext("input") or "").strip()


def request(raw: bytes) -> tuple[str, bool]:
    if _native is not None:
        result = _native.voice_request(raw, _unframe)
        if result is not None:
            text, framed = result
            return (Superseded() if text is None else text), framed
    body = json.loads(raw.decode("utf-8", errors="replace"))
    return delegation_request(body) if isinstance(body, dict) else ("", False)


def delegation_request(body: Mapping[str, Any]) -> tuple[str, bool]:
    """Only V3 envelopes expect speech instructions. Plain Responses clients consume raw text."""
    def _item_text(item: Mapping[str, Any]) -> str:
        c = item.get("content")
        if isinstance(c, str):
            return c.strip()
        if isinstance(c, list):
            parts = [
                str(p.get("text") or p.get("transcript") or "").strip()
                for p in c
                if isinstance(p, Mapping) and str(p.get("text") or p.get("transcript") or "").strip()
            ]
            deleg_parts = [t for t in parts if t.startswith("<realtime_delegation>")]
            return deleg_parts[-1] if deleg_parts else (" ".join(parts).strip() if parts else "")
        return ""

    framed = False
    items = body.get("input")
    if not isinstance(items, list):
        return "", framed
    msg_items = [it for it in items if isinstance(it, Mapping) and it.get("role") in {"user", "assistant"}]
    users = [it for it in msg_items if it.get("role") == "user"]
    if not users:
        return "", framed
    raw = _item_text(users[-1])
    framed = raw.startswith("<realtime_delegation>")
    if framed:
        decoded_input = _unframe(raw)
        if decoded_input is None:
            return Superseded(), True
        raw = decoded_input
    # Preserve preceding spoken turns from this live voice call so requests like
    # "zet dit / een samenvatting op mijn Telegram" have full conversation context!
    prior_lines: list[str] = []
    last_user_idx = max(i for i, it in enumerate(msg_items) if it is users[-1])
    for it in msg_items[max(0, last_user_idx - 6) : last_user_idx]:
        txt = _item_text(it)
        if not txt or txt.startswith("<realtime_delegation>"):
            continue
        if it.get("role") == "assistant" and txt.startswith("Spreek exact uit: "):
            try:
                decoded = json.loads(txt.removeprefix("Spreek exact uit: "))
            except ValueError:
                continue
            if not isinstance(decoded, str):
                continue
            txt = decoded
        lbl = "Gebruiker" if it.get("role") == "user" else "Eva"
        prior_lines.append(f"{lbl}: {txt[:260]}")
    if prior_lines and raw:
        combined = f"{raw}\n[Eerder in dit lopende spraakgesprek: {' | '.join(prior_lines[-4:])}]"
        return combined[:4096], framed
    return raw[:4096], framed


def created(req_id: str) -> bytes:
    if _native is not None:
        return _native.voice_created(req_id)
    init_ev = {
        "type": "response.created",
        "sequence_number": 0,
        "response": {
            "id": f"resp_{req_id}",
            "object": "response",
            "status": "in_progress",
            "output": [],
            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        },
    }
    return f"event: response.created\ndata: {json.dumps(init_ev, ensure_ascii=False)}\n\n".encode("utf-8")


def completion(reply_text: str, req_id: str, *, start_seq: int = 1) -> bytes:
    if _native is not None and -(2**63) <= start_seq <= 2**63 - 6:
        return _native.voice_completion(reply_text, req_id, start_seq)
    msg = {
        "id": f"msg_{req_id}",
        "type": "message",
        "role": "assistant",
        "phase": "final_answer",
        "status": "completed",
        "content": [{"type": "output_text", "text": reply_text, "annotations": []}],
    }
    resp_obj = {
        "id": f"resp_{req_id}",
        "object": "response",
        "status": "completed",
        "output": [msg] if reply_text else [],
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }
    events = [
        {"type": "response.output_item.added", "output_index": 0, "item": {**msg, "status": "in_progress", "content": []}},
        {
            "type": "response.content_part.added",
            "item_id": msg["id"],
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
        },
        {
            "type": "response.output_text.delta",
            "item_id": msg["id"],
            "output_index": 0,
            "content_index": 0,
            "delta": reply_text,
        },
        {
            "type": "response.output_text.done",
            "item_id": msg["id"],
            "output_index": 0,
            "content_index": 0,
            "text": reply_text,
        },
        {"type": "response.output_item.done", "output_index": 0, "item": msg},
        {"type": "response.completed", "response": resp_obj},
    ]
    chunks: list[bytes] = []
    for offset, ev in enumerate(events if reply_text else events[-1:]):
        ev["sequence_number"] = start_seq + offset
        chunks.append(f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
    return b"".join(chunks)
