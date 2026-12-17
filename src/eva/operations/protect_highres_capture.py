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
from typing import Any, Callable
from urllib.parse import quote, urlsplit, urlunsplit

from eva.data_paths import runtime_data_dir

_CAMERAS_CACHE_LOCK = threading.Lock()
_CAMERAS_CACHE: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = {}
_CAMERAS_CACHE_TTL_S = 30.0
_MAX_JPEG_BYTES = 2_000_000
_SAFE_CAM_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

_SENSOR_SUFFIX_RE = re.compile(
    r"(?:_?(?:person_detected|persoon_gedetecteerd|person|persoon|motion|beweging))(_\d+)?$",
    re.IGNORECASE,
)
_FRIENDLY_SUFFIX_RE = re.compile(
    r"\s+(?:person\s+detected|persoon\s+gedetecteerd|person|persoon|motion|beweging|"
    r"high\s+resolution\s+channel|low\s+resolution\s+channel|medium\s+resolution\s+channel)$",
    re.IGNORECASE,
)


def _jpeg_dimensions_pure(data: bytes) -> tuple[int, int]:
    """Parse `(width, height)` from a JPEG SOF marker without requiring Pillow."""
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        return 0, 0
    i = 2
    n = len(data)
    while i + 3 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in {0xD8, 0xD9, 0x01} or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            break
        seg_len = int.from_bytes(data[i : i + 2], "big")
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            if seg_len >= 7:
                h = int.from_bytes(data[i + 3 : i + 5], "big")
                w = int.from_bytes(data[i + 5 : i + 7], "big")
                return w, h
            break
        i += seg_len
    return 0, 0


def image_dimensions(image_bytes: bytes) -> tuple[int, int]:
    """Return `(width, height)` for valid image bytes, or `(0, 0)` on unreadable input."""
    if not image_bytes:
        return 0, 0
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            return int(w), int(h)
    except Exception:
        return _jpeg_dimensions_pure(image_bytes)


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
    exp = (expected_host or "").strip().lower()
    raw = (stream_url or "").strip()
    if not exp or not raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"rtsp", "rtsps"}:
        return None
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").strip().lower()
    if not host or host != exp:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    if not parsed.path.startswith("/"):
        return None
    host_net = f"[{host}]" if ":" in host else host
    netloc = f"{host_net}:{port}" if port is not None else host_net
    return urlunsplit((scheme, netloc, parsed.path, "", ""))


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
    if not cameras:
        return None
    raw_needles = [
        _FRIENDLY_SUFFIX_RE.sub("", (camera_hint or "").strip()).strip(),
        (camera_entity_id or "").strip(),
    ]
    needles = [re.sub(r"[._]+", " ", n).strip().casefold() for n in raw_needles if n]
    if not needles:
        return cameras[0] if len(cameras) == 1 else None

    wants_package = any(("package" in n or "pakket" in n) for n in needles)
    if wants_package:
        cameras = [c for c in cameras if any(k in str(c.get("name") or "").casefold() for k in ("package", "pakket"))]
        if not cameras:
            return None

    for c in cameras:
        cid = str(c.get("id") or "").casefold()
        cname = str(c.get("name") or "").casefold()
        if any(n == cid or n == cname for n in needles):
            return c

    stop_words = {"camera", "high", "low", "medium", "resolution", "channel", "pro", "poe", "de", "het", "van", "bij"}
    q_tokens = {
        w
        for n in needles
        for w in re.split(r"[^a-z0-9]+", n)
        if len(w) >= 2 and w not in stop_words
    }
    scored: list[tuple[int, dict[str, Any]]] = []
    for c in cameras:
        cname = str(c.get("name") or "").casefold()
        c_tokens = {w for w in re.split(r"[^a-z0-9]+", cname) if len(w) >= 2 and w not in stop_words}
        score = 0
        for n in needles:
            if cname and cname in n:
                score += 40
            elif n and n in cname:
                score += 30
        score += len(q_tokens & c_tokens) * 15
        if score > 0:
            scored.append((score, c))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    # Never guess ambiguously when two cameras tie for the top match score.
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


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

    for svc in hub.list_services():
        if svc.get("service_kind") != "unifi_protect" or not svc.get("has_credential"):
            continue
        sid = str(svc.get("service_id") or "")
        if required_source is not None and required_source[0] != sid:
            continue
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
        if required_source is not None:
            # Scheduled observation never falls back to a similarly named device.
            matches = [c for c in cams if c.get("id") == required_source[1] and c.get("name") == camera_hint]
            cam = matches[0] if len(matches) == 1 else None
        else:
            cam = _match_protect_camera(cams, camera_hint=camera_hint, camera_entity_id=camera_entity_id)
        if cam is None:
            continue
        cam_id = str(cam.get("id") or "").strip()
        if not _SAFE_CAM_ID_RE.fullmatch(cam_id):
            continue
        cam_id_q = quote(cam_id, safe="")
        cam_name = str(cam.get("name") or cam_id)
        raw_flags = cam.get("featureFlags")
        flags: dict[str, Any] = raw_flags if isinstance(raw_flags, dict) else {}
        supports_fhd = bool(flags.get("supportFullHdSnapshot", True))

        # 1. Fast HTTP Full-HD snapshot when supported by the camera
        if supports_fhd and stream_reader is None:
            try:
                st, r_hdrs, raw = hub._http_request(
                    base_url,
                    "GET",
                    f"/proxy/protect/integration/v1/cameras/{cam_id_q}/snapshot?highQuality=true",
                    headers=dict(hdrs, Accept="image/jpeg, */*"),
                    verify_tls=verify_tls,
                )
            except Exception:
                st, r_hdrs, raw = 0, {}, b""
            if st == 200 and len(raw) > 512 and raw.startswith(b"\xff\xd8\xff"):
                w, _ = image_dimensions(raw)
                if w >= min_width:
                    ct_raw = (r_hdrs.get("content-type") or "image/jpeg").split(";", 1)[0].strip().lower()
                    ct = "image/jpeg" if ct_raw in {"", "image/jpg"} else ct_raw
                    return _fit_jpeg_within_limit(raw), ct, cam_name

        # 2. High-resolution RTSPS stream single-frame grab (e.g. 4K on cameras without FHD HTTP snapshots)
        try:
            st_rt, _, raw_rt = hub._http_request(
                base_url,
                "GET",
                f"/proxy/protect/integration/v1/cameras/{cam_id_q}/rtsps-stream",
                headers=dict(hdrs, Accept="application/json"),
                verify_tls=verify_tls,
            )
        except Exception:
            st_rt, raw_rt = 0, b""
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
                    read = stream_reader or _capture_rtsp_frame_ffmpeg
                    frame = read(clean_url, timeout_s=ffmpeg_timeout_s)
                    if frame is not None:
                        return frame, "image/jpeg", cam_name
    return None


fit_jpeg_within_limit = _fit_jpeg_within_limit

__all__ = [
    "capture_protect_highres_frame",
    "fit_jpeg_within_limit",
    "image_dimensions",
    "resolve_sensor_camera_hint",
]
