"""Generic high-resolution camera frame capture via configured UniFi Protect API v1."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from eva.adapters.local_tokenizer import native_text

from eva.data_paths import runtime_data_dir

_CAMERAS_CACHE_LOCK = threading.Lock()
_CAMERAS_CACHE: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = {}
_CAMERAS_CACHE_TTL_S = 30.0
_MAX_JPEG_BYTES = 2_000_000


def _jpeg_dimensions_pure(data: bytes) -> tuple[int, int]:
    return native_text().jpeg_dimensions(data)


def image_dimensions(image_bytes: bytes) -> tuple[int, int]:
    """Return `(width, height)` for valid image bytes, or `(0, 0)` on unreadable input."""
    if not image_bytes:
        return 0, 0
    if image_bytes.startswith(b"\xff\xd8") and (dims := _jpeg_dimensions_pure(image_bytes)) != (0, 0):
        return dims
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            return int(w), int(h)
    except Exception:
        return 0, 0


def resolve_sensor_camera_hint(entity_id: str, friendly_name: str = "") -> str:
    """Derive a clean, vendor-neutral camera hint from a HA person-detection sensor."""
    return native_text().camera_hint(entity_id or "", friendly_name or "")


def _fit_jpeg_within_limit(raw_jpeg: bytes, *, max_bytes: int = _MAX_JPEG_BYTES) -> bytes:
    """Keep a captured high-res JPEG within CameraSnapshot's byte limit while preserving sharpness."""
    if len(raw_jpeg) <= max_bytes:
        return raw_jpeg
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(raw_jpeg)) as img:
            rgb = img.convert("RGB")
            smallest: bytes | None = None
            for quality, max_edge in ((85, 3840), (82, 2560), (78, 1920), (70, 1280), (60, 960), (50, 720)):
                cur = rgb
                longest = max(cur.width, cur.height)
                if longest > max_edge:
                    scale = max_edge / float(longest)
                    cur = cur.resize((max(1, round(cur.width * scale)), max(1, round(cur.height * scale))))
                out = io.BytesIO()
                cur.save(out, format="JPEG", quality=quality, optimize=True)
                data = out.getvalue()
                if smallest is None or len(data) < len(smallest):
                    smallest = data
                if len(data) <= max_bytes:
                    return data
            if smallest is not None:
                return smallest
    except Exception:
        pass
    return raw_jpeg


def _strip_rtsp_query_and_validate(stream_url: str, expected_host: str) -> str | None:
    """Validate an RTSP/RTSPS URL stays on the configured controller host and strip `?enableSrtp`."""
    return native_text().camera_rtsp(stream_url or "", expected_host or "")


def _capture_rtsp_frame_ffmpeg(clean_url: str, *, timeout_s: float = 6.0) -> bytes | None:
    """Grab one crisp MJPEG frame in memory via `ffmpeg` without writing temp files or logging URLs."""
    if not clean_url or not clean_url.startswith(("rtsp://", "rtsps://")):
        return None
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-rtsp_transport",
        "tcp",
        "-i",
        clean_url,
        "-frames:v",
        "1",
        "-q:v",
        "3",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(  # noqa: S603 - pinned ffmpeg binary, validated local RTSP URL, shell=False
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=max(1.0, float(timeout_s)),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    data = proc.stdout or b""
    if proc.returncode != 0 or len(data) < 512 or not data.startswith(b"\xff\xd8\xff"):
        return None
    return _fit_jpeg_within_limit(data)


def _match_protect_camera(
    cameras: list[dict[str, Any]], *, camera_hint: str, camera_entity_id: str = ""
) -> dict[str, Any] | None:
    return native_text().camera_protect_match(cameras, camera_hint or "", camera_entity_id or "")


def _list_protect_cameras_cached(
    hub: Any, service_id: str, cfg: dict[str, Any], headers: dict[str, str], *, verify_tls: bool
) -> list[dict[str, Any]]:
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    cache_key = (str(getattr(hub, "runtime_root", "")), service_id, base_url)
    now = time.monotonic()
    with _CAMERAS_CACHE_LOCK:
        hit = _CAMERAS_CACHE.get(cache_key)
        if hit is not None and (now - hit[0]) <= _CAMERAS_CACHE_TTL_S:
            return list(hit[1])
    try:
        st, _, raw = hub._http_request(
            base_url, "GET", "/proxy/protect/integration/v1/cameras", headers=headers, verify_tls=verify_tls
        )
    except Exception:
        return []
    if st != 200 or not raw:
        return []
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return []
    cams = [c for c in parsed if isinstance(c, dict) and c.get("id")] if isinstance(parsed, list) else []
    with _CAMERAS_CACHE_LOCK:
        if len(_CAMERAS_CACHE) >= 32 and cache_key not in _CAMERAS_CACHE:
            _CAMERAS_CACHE.pop(next(iter(_CAMERAS_CACHE)))
        _CAMERAS_CACHE[cache_key] = (now, cams)
    return list(cams)


def capture_protect_highres_frame(
    *,
    camera_hint: str,
    camera_entity_id: str = "",
    runtime_root: Path | None = None,
    required_source: tuple[str, str] | None = None,
    min_width: int = 1280,
    ffmpeg_timeout_s: float = 6.0,
    stream_reader: Callable[..., bytes | None] | None = None,
) -> tuple[bytes, str, str] | None:
    """Fetch a high-resolution JPEG frame for a camera via a configured `unifi_protect` integration.

    Uses `/snapshot?highQuality=true` when the camera supports Full-HD HTTP snapshots, and falls
    back to grabbing a single frame from the camera's `high` RTSPS stream via `ffmpeg` when the
    camera reports `supportFullHdSnapshot: false` (or returns a small snapshot).
    Returns `(jpeg_bytes, content_type, camera_name)` or `None` if unavailable.
    """
    try:
        from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

        if runtime_root is not None:
            rt_root = Path(runtime_root)
        else:
            mp_dir = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
            rt_root = Path(mp_dir).parents[1] if mp_dir and len(Path(mp_dir).parents) >= 2 else runtime_data_dir()
        if not rt_root.is_dir():
            return None
        hub = UniversalIntegrationHub(rt_root)
    except Exception:
        return None

    return native_text().camera_protect_capture(
        hub, camera_hint or "", camera_entity_id or "", min_width, ffmpeg_timeout_s, stream_reader, required_source,
    )


fit_jpeg_within_limit = _fit_jpeg_within_limit

__all__ = [
    "capture_protect_highres_frame",
    "fit_jpeg_within_limit",
    "image_dimensions",
    "resolve_sensor_camera_hint",
]
