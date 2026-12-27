"""Event-only Protect sampling. No clips, temporary images or credentials on disk."""
from __future__ import annotations

from datetime import UTC, datetime
import shutil
import subprocess
import threading
import time

from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
from eva.operations.camera_frames import PERSON_OFFSETS, capture_person
from eva.operations.protect_highres_capture import capture_protect_highres_frame, fit_jpeg_within_limit

_LIMIT = 6
_SLOTS = threading.BoundedSemaphore(3)


def _jpegs(data: bytes):
    """ffmpeg emits complete JPEGs without a multipart envelope."""
    pos = 0
    frames = []
    while len(frames) < _LIMIT and data.startswith(b"\xff\xd8\xff", pos):
        end = data.find(b"\xff\xd9", pos + 3)
        if end < 0:
            break
        if 512 <= end + 2 - pos <= 4_194_304:
            image = fit_jpeg_within_limit(data[pos:end + 2])
            if image and len(image) <= 2_000_000 and image not in frames:
                frames.append(image)
        pos = end + 2
    return frames


def _sample(url: str, deadline: float):
    """Only invoked for the validated, pinned Protect camera stream."""
    binary = shutil.which("ffmpeg")
    timeout = deadline - time.monotonic()
    if not binary or timeout < 1:
        return []
    cmd = [
        binary, "-nostdin", "-hide_banner", "-loglevel", "quiet", "-rtsp_transport", "tcp",
        "-probesize", "2000000", "-analyzeduration", "200000", "-threads", "2", "-i", url,
        "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", "fps=5/2", "-frames:v", str(_LIMIT),
        "-q:v", "3", "-threads", "2", "-fs", "12582912", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
    ]
    try:
        job = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as stopped:
        return _jpegs(stopped.stdout or b"")
    except OSError:
        return []
    return _jpegs(job.stdout) if job.returncode == 0 else []


def event_series(camera_id, label, root):
    """Select the camera once. Never mix pictures from different stream tiers or devices."""
    if not camera_id or not _SLOTS.acquire(blocking=False):
        return []
    deadline = time.monotonic() + 5.0
    images = []

    def grab(url, **kwargs):
        images[:] = _sample(url, deadline)
        return images[0] if images else None

    try:
        result = capture_protect_highres_frame(camera_hint=label, camera_entity_id=camera_id,
            runtime_root=root, stream_reader=grab)
        if result is None or not images:
            return []
        _, _, name = result
        at = datetime.now(UTC)
        return [(raw, CameraSnapshot(camera_id, "image/jpeg", raw, at), name or label) for raw in images]
    except Exception:
        # Never include transport errors (which may contain stream tokens) in user text.
        return []
    finally:
        _SLOTS.release()


def select_person(controller, capture, offsets, stop, camera_id, label):
    """Motion analysis uses one short stream. Ring, package and injected sources retain their paths."""
    if (offsets == PERSON_OFFSETS and controller._capture_highres is None
            and (stop is None or not stop.is_set())):
        frames = event_series(camera_id, label, controller.runtime_root)
        if frames:
            # Even one surviving image from a burst still requires independent confirmation.
            return capture_person(iter(frames).__next__, controller._analyze_faces,
                                  (0.0,) * max(1, len(frames) - 1), stop)
    return capture_person(capture, controller._analyze_faces, offsets, stop)
