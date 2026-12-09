"""Generic high-resolution camera frame capture via configured UniFi Protect API v1."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from eva.data_paths import runtime_data_dir

_CAMERAS_CACHE_LOCK = threading.Lock()
_CAMERAS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_CAMERAS_CACHE_TTL_S = 30.0
_MAX_JPEG_BYTES = 2_000_000

_SENSOR_SUFFIX_RE = re.compile(
    r"(?:_?(?:person_detected|persoon_gedetecteerd|person|persoon|motion|beweging))(_\d+)?$",
    re.IGNORECASE,
)
_FRIENDLY_SUFFIX_RE = re.compile(
    r"\s+(?:person\s+detected|persoon\s+gedetecteerd|person|persoon|motion|beweging|"
    r"high\s+resolution\s+channel|low\s+resolution\s+channel|medium\s+resolution\s+channel)$",
    re.IGNORECASE,
)


def image_dimensions(image_bytes: bytes) -> tuple[int, int]:
    """Return `(width, height)` for valid image bytes, or `(0, 0)` on unreadable input."""
    if not image_bytes:
        return 0, 0
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            return int(w), int(h)
    except Exception:
        return 0, 0


def resolve_sensor_camera_hint(entity_id: str, friendly_name: str = "") -> str:
    """Derive a clean, vendor-neutral camera hint from a HA person-detection sensor."""
    fn = re.sub(r"\s+", " ", (friendly_name or "").strip())
    if fn:
        cleaned = _FRIENDLY_SUFFIX_RE.sub("", fn).strip()
        if cleaned:
            return cleaned
    obj = (entity_id or "").strip().split(".", 1)[-1]
    if not obj:
        return ""
    m = _SENSOR_SUFFIX_RE.search(obj)
    if m:
        stem = obj[: m.start()].strip("_")
        suffix = m.group(1) or ""
        return f"{stem}{suffix}".strip("_")
    return obj


def _fit_jpeg_within_limit(raw_jpeg: bytes, *, max_bytes: int = _MAX_JPEG_BYTES) -> bytes:
    """Keep a captured high-res JPEG within CameraSnapshot's byte limit while preserving sharpness."""
    if len(raw_jpeg) <= max_bytes:
        return raw_jpeg
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_jpeg)) as img:
            rgb = img.convert("RGB")
            for quality, max_w in ((85, 3840), (82, 2560), (78, 1920)):
                cur = rgb
                if cur.width > max_w:
                    scale = max_w / float(cur.width)
                    cur = cur.resize((max_w, max(1, round(cur.height * scale))))
                out = io.BytesIO()
                cur.save(out, format="JPEG", quality=quality, optimize=True)
                data = out.getvalue()
                if len(data) <= max_bytes:
                    return data
    except Exception:
        pass
    return raw_jpeg


def _strip_rtsp_query_and_validate(stream_url: str, expected_host: str) -> str | None:
    """Validate an RTSP/RTSPS URL stays on the configured controller host and strip `?enableSrtp`."""
    raw = (stream_url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return None
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in {"rtsp", "rtsps"}:
        return None
    host = (parsed.hostname or "").strip().lower()
    if not host or (expected_host and host != expected_host.lower()):
        return None
    if parsed.username or parsed.password:
        return None
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, "", ""))


def _capture_rtsp_frame_ffmpeg(clean_url: str, *, timeout_s: float = 6.0) -> bytes | None:
    """Grab one crisp MJPEG frame in memory via `ffmpeg` without writing temp files or logging URLs."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    cmd = [
        ffmpeg_bin,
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
    if not cameras:
        return None
    raw_needles = [
        _FRIENDLY_SUFFIX_RE.sub("", (camera_hint or "").strip()).strip(),
        (camera_entity_id or "").strip(),
    ]
    needles = [n.casefold() for n in raw_needles if n]
    if not needles:
        return cameras[0] if len(cameras) == 1 else None

    # Exact Protect camera id or exact display name match first
    for c in cameras:
        cid = str(c.get("id") or "").casefold()
        cname = str(c.get("name") or "").casefold()
        if any(n == cid or n == cname for n in needles):
            return c

    # Token overlap scoring (handles e.g. "G5 tuin High resolution channel" -> "G5 tuin")
    stop_words = {"camera", "high", "low", "medium", "resolution", "channel", "pro", "poe", "de", "het", "van", "bij"}
    q_tokens = {
        w
        for n in needles
        for w in re.split(r"[^a-z0-9]+", n)
        if len(w) >= 2 and w not in stop_words
    }
    best: tuple[int, dict[str, Any]] | None = None
    for c in cameras:
        cname = str(c.get("name") or "").casefold()
        c_tokens = {w for w in re.split(r"[^a-z0-9]+", cname) if len(w) >= 2 and w not in stop_words}
        score = 0
        for n in needles:
            if cname and cname in n:
                score += 40
            elif n and n in cname:
                score += 30
        overlap = q_tokens & c_tokens
        score += len(overlap) * 15
        if score > 0 and (best is None or score > best[0]):
            best = (score, c)
    return best[1] if best is not None else None


def _list_protect_cameras_cached(
    hub: Any, service_id: str, cfg: dict[str, Any], headers: dict[str, str], *, verify_tls: bool
) -> list[dict[str, Any]]:
    now = time.monotonic()
    with _CAMERAS_CACHE_LOCK:
        hit = _CAMERAS_CACHE.get(service_id)
        if hit is not None and (now - hit[0]) <= _CAMERAS_CACHE_TTL_S:
            return list(hit[1])
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    st, _, raw = hub._http_request(
        base_url, "GET", "/proxy/protect/integration/v1/cameras", headers=headers, verify_tls=verify_tls
    )
    if st != 200 or not raw:
        return []
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return []
    cams = [c for c in parsed if isinstance(c, dict) and c.get("id")] if isinstance(parsed, list) else []
    with _CAMERAS_CACHE_LOCK:
        _CAMERAS_CACHE[service_id] = (now, cams)
    return list(cams)


def capture_protect_highres_frame(
    *,
    camera_hint: str,
    camera_entity_id: str = "",
    runtime_root: Path | None = None,
    min_width: int = 1280,
    ffmpeg_timeout_s: float = 6.0,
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

    for svc in hub.list_services():
        if svc.get("service_kind") != "unifi_protect" or not svc.get("has_credential"):
            continue
        sid = str(svc.get("service_id") or "")
        cfg = hub._load_service_cfg(sid)
        if not isinstance(cfg, dict):
            continue
        base_url = str(cfg.get("base_url") or "").rstrip("/")
        if not base_url:
            continue
        verify_tls = bool(cfg.get("verify_tls", False))
        try:
            user, secret = hub._get_credentials(sid)
            hdrs = hub._unifi_headers(cfg, user, secret)
        except Exception:
            continue
        cams = _list_protect_cameras_cached(hub, sid, cfg, dict(hdrs, Accept="application/json"), verify_tls=verify_tls)
        cam = _match_protect_camera(cams, camera_hint=camera_hint, camera_entity_id=camera_entity_id)
        if cam is None:
            continue
        cam_id = str(cam["id"])
        cam_name = str(cam.get("name") or cam_id)
        flags = cam.get("featureFlags") if isinstance(cam.get("featureFlags"), dict) else {}
        supports_fhd = bool(flags.get("supportFullHdSnapshot", True))

        # 1. Fast HTTP Full-HD snapshot when supported by the camera
        if supports_fhd:
            st, r_hdrs, raw = hub._http_request(
                base_url,
                "GET",
                f"/proxy/protect/integration/v1/cameras/{cam_id}/snapshot?highQuality=true",
                headers=dict(hdrs, Accept="image/jpeg, */*"),
                verify_tls=verify_tls,
            )
            if st == 200 and len(raw) > 512 and raw.startswith(b"\xff\xd8\xff"):
                w, _ = image_dimensions(raw)
                if w >= min_width:
                    ct = (r_hdrs.get("content-type") or "image/jpeg").split(";", 1)[0].strip() or "image/jpeg"
                    return _fit_jpeg_within_limit(raw), ct, cam_name

        # 2. High-resolution RTSPS stream single-frame grab (e.g. 4K on cameras without FHD HTTP snapshots)
        st_rt, _, raw_rt = hub._http_request(
            base_url,
            "GET",
            f"/proxy/protect/integration/v1/cameras/{cam_id}/rtsps-stream",
            headers=dict(hdrs, Accept="application/json"),
            verify_tls=verify_tls,
        )
        if st_rt == 200 and raw_rt:
            try:
                rt_obj = json.loads(raw_rt.decode("utf-8", errors="replace"))
            except ValueError:
                rt_obj = {}
            if isinstance(rt_obj, dict):
                expected_host = urlsplit(base_url).hostname or ""
                for tier in ("high", "medium"):
                    cand_url = rt_obj.get(tier)
                    if not isinstance(cand_url, str) or not cand_url.strip():
                        continue
                    clean_url = _strip_rtsp_query_and_validate(cand_url, expected_host)
                    if not clean_url:
                        continue
                    frame = _capture_rtsp_frame_ffmpeg(clean_url, timeout_s=ffmpeg_timeout_s)
                    if frame is not None:
                        return frame, "image/jpeg", cam_name
    return None


__all__ = [
    "capture_protect_highres_frame",
    "image_dimensions",
    "resolve_sensor_camera_hint",
]
