"""Generic temporary live-overlay & HA MJPEG camera stream proxy for `/wand` (#324).

Provides a channel-agnostic, event-driven overlay slot on Eva's existing wall
dashboard so any Home Assistant camera live stream (`multipart/x-mixed-replace`)
or temporary notice can appear over the board (and wake the screensaver), then
automatically return to the family board after `duration_seconds` or on user tap.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit

_CAMERA_ENTITY_RE = re.compile(r"^camera\.[a-z0-9_]{1,120}$")
_SAFE_OVERLAY_ID_RE = re.compile(r"^ovl_[a-z0-9]{6,24}$")
_VALID_KINDS = frozenset({"live_camera", "notice", "media"})
_STATE_LOCK = threading.Lock()
_ACTIVE_STREAMS_LOCK = threading.Lock()
_ACTIVE_STREAMS = 0
_MAX_CONCURRENT_STREAMS = 3
_STAT_CACHE_LOCK = threading.Lock()
_STAT_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, Any] | None]] = {}


def validate_camera_entity_id(entity_id: str) -> str:
    """Strictly validate a Home Assistant camera entity ID (blocks SSRF/traversal)."""
    clean = str(entity_id or "").strip().lower()
    if not _CAMERA_ENTITY_RE.fullmatch(clean):
        raise ValueError(
            "Ongeldige camera entity_id; verwacht formaat `camera.<naam>` met alleen kleine letters, cijfers en `_`."
        )
    return clean


def _overlay_state_path(runtime_root: Path) -> Path:
    return Path(runtime_root) / "work" / "model-providers" / "wall-overlay-state.json"


def _atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb", closefd=True) as fh:
            fh.write(raw)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _read_overlay_doc(path: Path) -> dict[str, Any] | None:
    key = str(path)
    try:
        st = path.stat() if not path.is_symlink() else None
    except OSError:
        st = None
    if st is None:
        with _STAT_CACHE_LOCK:
            _STAT_CACHE.pop(key, None)
        return None
    sig = (st.st_mtime_ns, st.st_ino, st.st_size)
    with _STAT_CACHE_LOCK:
        cached = _STAT_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return dict(cached[1]) if cached[1] is not None else None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        doc = parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        doc = None
    with _STAT_CACHE_LOCK:
        _STAT_CACHE[key] = (sig, dict(doc) if doc is not None else None)
    return doc


def note_rendered(runtime_root: Path, key: str, event: str) -> None:
    path = _overlay_state_path(runtime_root).with_name("wall-frame.json")
    _atomic_write_private_json(path, {"overlay_id": key, "event": event})


def wait_for_frame(runtime_root: Path, key: str, seconds: float = 2.0) -> str | None:
    path = _overlay_state_path(runtime_root).with_name("wall-frame.json")
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        reply = _read_overlay_doc(path) or {}
        if reply.get("overlay_id") == key and reply.get("event") in ("direct-video", "relay-image"):
            return str(reply["event"])
        time.sleep(0.08)
    return None


def camera_result(root: Path, ov: dict[str, Any]) -> dict[str, Any]:
    frame = wait_for_frame(root, ov["overlay_id"])
    return {"ok": True, "overlay": ov, "frame_confirmed": bool(frame),
            "message_nl": ("Het scherm heeft camerabeeld ontvangen." if frame else
                           "De camera is aangevraagd. Het scherm heeft nog geen beeld bevestigd.")}


def show_wall_overlay(
    runtime_root: Path,
    *,
    kind: str = "live_camera",
    title: str = "",
    subtitle: str = "",
    camera_entity_id: str = "",
    media_ref: str = "",
    muted: bool = True,
    duration_seconds: int = 45,
    source: str = "eva",
    wake_screensaver: bool = True,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Activate a bounded temporary overlay on `/wand` (live camera video or notice)."""
    clean_kind = str(kind or "live_camera").strip().lower()
    if clean_kind not in _VALID_KINDS:
        raise ValueError(f"Ongeldig overlay-type `{clean_kind}`; kies `live_camera` of `notice`.")

    if clean_kind == "media" and (not re.fullmatch(r"youtube:[a-zA-Z0-9_-]{11}", media_ref)
                                   or not re.fullmatch(r"screen:[0-9a-f]{32}", source)):
        raise ValueError("Ongeldige media of schermbestemming.")
    clean_cam = ""
    if clean_kind == "live_camera":
        clean_cam = validate_camera_entity_id(camera_entity_id)

    try:
        dur = int(duration_seconds)
    except (TypeError, ValueError):
        dur = 45
    dur = max(5, min(14400 if clean_kind == "media" else 300, dur))

    clean_title = re.sub(r"\s+", " ", str(title or "")).strip()[:96]
    if not clean_title:
        clean_title = "Live camerabeeld" if clean_kind == "live_camera" else "Melding"
    clean_sub = re.sub(r"\s+", " ", str(subtitle or "")).strip()[:180]
    clean_src = re.sub(r"[^a-zA-Z0-9_.:-]+", "_", str(source or "eva").strip())[:48] or "eva"

    now_i = int(time.time()) if now_epoch is None else int(now_epoch)
    overlay_id = f"ovl_{secrets.token_hex(6)}"
    doc: dict[str, Any] = {
        "contract": "EvaWallOverlay/v1",
        "overlay_id": overlay_id,
        "kind": clean_kind,
        "title": clean_title,
        "subtitle": clean_sub,
        "camera_entity_id": clean_cam,
        **({"media_ref": media_ref, "muted": muted} if clean_kind == "media" else {}),
        "duration_seconds": dur,
        "wake_screensaver": bool(wake_screensaver),
        "source": clean_src,
        "created_at_epoch": now_i,
        "expires_at_epoch": now_i + dur,
        "dismissed": False,
    }
    path = _overlay_state_path(runtime_root)
    with _STATE_LOCK:
        _atomic_write_private_json(path, doc)
    return {**doc, "remaining_seconds": dur, "active": True}


def dismiss_wall_overlay(
    runtime_root: Path,
    *,
    overlay_id: str = "",
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Dismiss the currently active wall overlay (optionally matching `overlay_id`)."""
    clean_id = str(overlay_id or "").strip()
    if clean_id and not _SAFE_OVERLAY_ID_RE.fullmatch(clean_id):
        raise ValueError("Ongeldige overlay_id.")
    now_i = int(time.time()) if now_epoch is None else int(now_epoch)
    path = _overlay_state_path(runtime_root)
    with _STATE_LOCK:
        cur = _read_overlay_doc(path)
        if cur is None or bool(cur.get("dismissed", False)):
            return {"ok": True, "dismissed": False, "active": False}
        exp = cur.get("expires_at_epoch")
        if not isinstance(exp, int) or isinstance(exp, bool) or exp <= now_i:
            return {"ok": True, "dismissed": False, "active": False}
        if clean_id and str(cur.get("overlay_id") or "") != clean_id:
            return {"ok": True, "dismissed": False, "active": True, "overlay_id": str(cur.get("overlay_id") or "")}
        updated = dict(cur)
        updated["dismissed"] = True
        updated["dismissed_at_epoch"] = now_i
        _atomic_write_private_json(path, updated)
    return {"ok": True, "dismissed": True, "active": False, "overlay_id": str(cur.get("overlay_id") or "")}


def get_active_wall_overlay(
    runtime_root: Path,
    *,
    now_epoch: int | None = None,
) -> dict[str, Any] | None:
    """Return the currently active non-expired wall overlay, or `None`."""
    now_i = int(time.time()) if now_epoch is None else int(now_epoch)
    doc = _read_overlay_doc(_overlay_state_path(runtime_root))
    if not doc or bool(doc.get("dismissed", False)):
        return None
    expires = doc.get("expires_at_epoch")
    if not isinstance(expires, int) or isinstance(expires, bool) or expires <= now_i:
        return None
    kind = str(doc.get("kind") or "")
    if kind not in _VALID_KINDS:
        return None
    cam = str(doc.get("camera_entity_id") or "")
    if kind == "live_camera" and not _CAMERA_ENTITY_RE.fullmatch(cam):
        return None
    remaining = max(1, expires - now_i)
    return {
        "contract": "EvaWallOverlay/v1",
        "overlay_id": str(doc.get("overlay_id") or ""),
        "kind": kind,
        "title": str(doc.get("title") or ""),
        "subtitle": str(doc.get("subtitle") or ""),
        "camera_entity_id": cam,
        **({"media_ref": doc.get("media_ref"), "muted": doc.get("muted") is not False} if kind == "media" else {}),
        "duration_seconds": int(doc.get("duration_seconds") or remaining),
        "remaining_seconds": remaining,
        "wake_screensaver": bool(doc.get("wake_screensaver", True)),
        "source": str(doc.get("source") or "eva"),
        "created_at_epoch": int(doc.get("created_at_epoch") or now_i),
        "expires_at_epoch": expires,
        "active": True,
    }


def resolve_ha_connection(runtime_root: Path) -> tuple[str, str]:
    """Read configured Home Assistant base URL and Bearer token from runtime config."""
    ha_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
    tok_file = os.environ.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "").strip()

    env_path = Path(runtime_root) / "runtime.env"
    if (not ha_url or not tok_file) and env_path.is_file() and not env_path.is_symlink():
        try:
            for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "EVA_HOME_ASSISTANT_URL" and not ha_url:
                    ha_url = v
                elif k == "EVA_HOME_ASSISTANT_TOKEN_FILE" and not tok_file:
                    tok_file = v
        except OSError:
            pass

    if not tok_file:
        default_tok = Path(runtime_root) / "secrets" / "home-assistant-token"
        if default_tok.is_file():
            tok_file = str(default_tok)

    if not ha_url or not tok_file:
        raise RuntimeError("Home Assistant is niet geconfigureerd voor live camerastreams.")
    parsed = urlsplit(ha_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError("Ongeldige Home Assistant URL.")
    tp = Path(tok_file)
    if not tp.is_file() or tp.is_symlink():
        raise RuntimeError("Home Assistant tokenbestand niet gevonden.")
    token = tp.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("Home Assistant token is leeg.")
    return ha_url.rstrip("/"), token


async def open_ha_camera_mjpeg_stream(
    runtime_root: Path,
    *,
    entity_id: str,
    connect_timeout: float = 8.0,
) -> tuple[str, AsyncIterator[bytes]]:
    """Open a bounded live MJPEG stream from Home Assistant `/api/camera_proxy_stream/<entity>`."""
    global _ACTIVE_STREAMS
    import httpx

    clean_cam = validate_camera_entity_id(entity_id)
    ha_url, token = resolve_ha_connection(runtime_root)
    stream_url = f"{ha_url}/api/camera_proxy_stream/{clean_cam}"

    with _ACTIVE_STREAMS_LOCK:
        if _ACTIVE_STREAMS >= _MAX_CONCURRENT_STREAMS:
            raise RuntimeError("Maximaal aantal gelijktijdige live camerastreams bereikt.")
        _ACTIVE_STREAMS += 1

    released = False

    def _release_slot() -> None:
        nonlocal released
        global _ACTIVE_STREAMS
        if released:
            return
        released = True
        with _ACTIVE_STREAMS_LOCK:
            _ACTIVE_STREAMS = max(0, _ACTIVE_STREAMS - 1)

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=connect_timeout, read=25.0, write=5.0, pool=5.0),
        follow_redirects=False,
    )
    stream_cm = client.stream(
        "GET",
        stream_url,
        headers={"Authorization": f"Bearer {token}", "Accept": "multipart/x-mixed-replace,*/*"},
    )
    entered = False
    try:
        resp = await stream_cm.__aenter__()
        entered = True
        if resp.status_code != 200:
            raise RuntimeError(f"Home Assistant camerastream gaf HTTP {resp.status_code} terug voor `{clean_cam}`.")
        content_type = resp.headers.get("content-type", "multipart/x-mixed-replace; boundary=--frameboundary")
        if not (
            content_type.lower().startswith("multipart/x-mixed-replace")
            or content_type.lower().startswith("image/jpeg")
        ):
            content_type = "multipart/x-mixed-replace; boundary=--frameboundary"
    except BaseException:
        if entered:
            try:
                await stream_cm.__aexit__(None, None, None)
            except BaseException:
                pass
        try:
            await client.aclose()
        except BaseException:
            pass
        _release_slot()
        raise

    async def _aiter() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_bytes(chunk_size=16_384):
                if chunk:
                    yield chunk
        except (httpx.HTTPError, OSError):
            return
        finally:
            try:
                try:
                    await stream_cm.__aexit__(None, None, None)
                except BaseException:
                    pass
                try:
                    await client.aclose()
                except BaseException:
                    pass
            finally:
                _release_slot()

    return content_type, _aiter()


__all__ = [
    "dismiss_wall_overlay",
    "get_active_wall_overlay",
    "open_ha_camera_mjpeg_stream",
    "resolve_ha_connection",
    "show_wall_overlay",
    "validate_camera_entity_id",
]
