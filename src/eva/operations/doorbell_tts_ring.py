"""Signed ephemeral LAN audio ring & multi-channel `/wand` + Telegram helpers for Doorbell Reflex (#191)."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import secrets
import socket
import time
from typing import Any

from eva.adapters.connectors.telegram import TelegramBotApiAdapter
from eva.data_paths import model_provider_dir

_MAX_TTS_CLIPS = 8
_TTS_CLIP_TTL_S = 90.0


def _atomic_write_json_0600(directory: Path, prefix: str, target: Path, payload: Any) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = directory / f"{prefix}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        os.write(fd, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)
    os.replace(str(tmp), str(target))


def detect_lan_ipv4() -> str:
    override = os.environ.get("EVA_APPLIANCE_LAN_HOST", "").strip()
    if override:
        return override
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return ""


def stage_doorbell_tts_clip(
    audio_bytes: bytes,
    mime_type: str = "audio/mpeg",
    *,
    mp_dir: Path | None = None,
) -> str:
    """Persist a short-lived (`90s`) signed audio clip in `model-providers/doorbell-tts/` for `:8765` LAN playback."""
    base = Path(mp_dir) if mp_dir is not None else model_provider_dir()
    clip_dir = base / "doorbell-tts"
    clip_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = time.time()
    existing = sorted(clip_dir.glob("*.json"), key=lambda p: p.stat().st_mtime if p.exists() else 0.0)
    for p in existing:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            if float(doc.get("expires_epoch") or 0.0) <= now:
                p.unlink(missing_ok=True)
        except Exception:
            p.unlink(missing_ok=True)
    remaining = sorted(clip_dir.glob("*.json"), key=lambda p: p.stat().st_mtime if p.exists() else 0.0)
    while len(remaining) >= _MAX_TTS_CLIPS:
        remaining.pop(0).unlink(missing_ok=True)

    token = secrets.token_urlsafe(24)
    target = clip_dir / f"{token}.json"
    payload = {
        "mime_type": mime_type or "audio/mpeg",
        "expires_epoch": now + _TTS_CLIP_TTL_S,
        "audio_b64": base64.b64encode(audio_bytes).decode("ascii"),
    }
    _atomic_write_json_0600(clip_dir, ".clip", target, payload)
    return token


def read_doorbell_tts_clip(token: str, *, mp_dir: Path | None = None) -> tuple[bytes, str] | None:
    """Read a valid non-expired doorbell TTS clip by unguessable token."""
    clean = (token or "").strip().removesuffix(".mp3").removesuffix(".wav")
    if not re.fullmatch(r"[A-Za-z0-9_-]{24,48}", clean):
        return None
    base = Path(mp_dir) if mp_dir is not None else model_provider_dir()
    path = base / "doorbell-tts" / f"{clean}.json"
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if float(doc.get("expires_epoch") or 0.0) <= time.time():
            path.unlink(missing_ok=True)
            return None
        raw = base64.b64decode(str(doc.get("audio_b64") or ""))
        mime = str(doc.get("mime_type") or "audio/mpeg")
        return (raw, mime) if raw else None
    except Exception:
        return None


def append_wall_proactive_alert(mp_dir: Path, *, title: str, text: str, kind: str = "doorbell_alert") -> dict[str, Any]:
    """Push an immediate `0o600` alert into `proactive-inbox.json` so `/wand` & Stage show and speak it."""
    inbox = mp_dir / "proactive-inbox.json"
    now_ms = int(time.time() * 1000)
    items = read_wall_proactive_alerts(mp_dir, since_ms=now_ms - 1_800_000)
    entry = {
        "id": f"db_{now_ms}_{secrets.token_hex(3)}",
        "created_ms": now_ms,
        "kind": kind,
        "title": title[:120],
        "text": text[:600],
        "outcome": "succeeded",
    }
    items = items[-23:] + [entry]
    _atomic_write_json_0600(mp_dir, ".proactive-inbox", inbox, items)
    return entry


def read_wall_proactive_alerts(mp_dir: Path, *, since_ms: int = 0) -> list[dict[str, Any]]:
    """Read bounded proactive alerts written by Core (`DoorbellReflexController`, etc.) for `:8765` `/wand` & Stage."""
    inbox = Path(mp_dir) / "proactive-inbox.json"
    if not inbox.is_file() or inbox.is_symlink():
        return []
    try:
        parsed = json.loads(inbox.read_text(encoding="utf-8"))
        raw_items: list[Any] = (
            parsed
            if isinstance(parsed, list)
            else (list(parsed["items"]) if isinstance(parsed, dict) and isinstance(parsed.get("items"), list) else [])
        )
        return [
            dict(x)
            for x in raw_items
            if isinstance(x, dict) and int(x.get("created_ms") or 0) >= since_ms
        ][-24:]
    except Exception:
        return []


def notify_household_telegram(
    *,
    bot_token: str,
    household_status: dict[str, Any],
    text: str,
    image_bytes: bytes | None = None,
) -> int:
    """Deliver doorbell/camera alert + optional snapshot photo to active residents on Telegram."""
    if not bot_token:
        return 0
    chat_ids: list[str] = []
    for m in household_status.get("members") or []:
        raw_uid = m.get("telegram_user_id") if isinstance(m, dict) else None
        if (
            isinstance(m, dict)
            and m.get("status") == "active"
            and m.get("role") in {"gezinshoofd", "gezin"}
            and type(raw_uid) is int
            and raw_uid > 0
            and raw_uid not in {1000000001, 1000000002}
        ):
            cid = str(raw_uid)
            if cid not in chat_ids:
                chat_ids.append(cid)
    fallback_cid = os.environ.get("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "").strip()
    if fallback_cid.isdigit() and int(fallback_cid) > 0 and fallback_cid not in chat_ids:
        chat_ids.append(fallback_cid)
    if not chat_ids:
        return 0
    adapter = TelegramBotApiAdapter(bot_token=bot_token, timeout_seconds=8)
    sent = 0
    for cid in chat_ids:
        try:
            if image_bytes and len(image_bytes) >= 256:
                adapter.send_photo_bytes(cid, filename="voordeur.jpg", raw_bytes=image_bytes, caption=text)
            else:
                adapter.call_envelope("sendMessage", {"chat_id": cid, "text": text[:4000]})
            sent += 1
        except Exception:
            continue
    return sent


__all__ = [
    "append_wall_proactive_alert",
    "detect_lan_ipv4",
    "notify_household_telegram",
    "read_doorbell_tts_clip",
    "read_wall_proactive_alerts",
    "stage_doorbell_tts_clip",
]
