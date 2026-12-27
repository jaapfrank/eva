"""Confirm a known layout locally. A mismatch never proves that an object is gone."""

from __future__ import annotations

import math
import subprocess

from eva.operations.protect_highres_capture import image_dimensions


def fingerprint(jpeg: bytes, size: tuple[int, int], regions: list[list[int]]) -> list[list[int]]:
    """Only coarse luminance patches leave the decoder. Never persist camera frames."""
    if (len(jpeg) > 8_000_000 or not jpeg.startswith(b"\xff\xd8")
            or image_dimensions(jpeg) != size or not 1 <= len(regions) <= 12):
        raise ValueError("unexpected frame")
    width, height = size
    filters = []
    for x, y, w, h in regions:
        if not (0 <= x < x + w <= width <= 8192 and 0 <= y < y + h <= height <= 4320):
            raise ValueError("invalid calibration")
        filters.append(f"crop={w}:{h}:{x}:{y},scale=12:12:flags=area,format=gray")
    inputs = "".join(f"[i{i}]" for i in range(len(filters)))
    outputs = "".join(f"[o{i}]" for i in range(len(filters)))
    graph = (f"[0:v]split={len(filters)}{inputs};"
             + "".join(f"[i{i}]{f}[o{i}];" for i, f in enumerate(filters))
             + (f"{outputs}vstack=inputs={len(filters)}" if len(filters)>1 else "[o0]null"))
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-threads", "1", "-f", "mjpeg", "-i", "pipe:0",
         "-filter_complex_threads", "1", "-filter_complex", graph, "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
        input=jpeg, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=5,
    ).stdout
    if len(raw) != 144 * len(filters):
        raise ValueError("incomplete frame")
    return [list(raw[i:i + 144]) for i in range(0, len(raw), 144)]


def similarity(left: list[int], right: list[int]) -> float:
    """Correlation tolerates a change in exposure. Reject flat or missing patches."""
    if len(left) != 144 or len(right) != 144:
        return -1
    a, b = sum(left)/144, sum(right)/144
    u, v = [x-a for x in left], [x-b for x in right]
    aa, bb = sum(x*x for x in u), sum(y*y for y in v)
    if min(aa, bb) < 144 * 1.5**2:
        return -1
    return sum(x*y for x, y in zip(u, v)) / math.sqrt(aa * bb)


def confirms(observed, references, minimum: float) -> bool:
    """Every required region must match the same verified scene."""
    return bool(observed) and 0.6 <= minimum <= 1 and any(
        len(ref) == len(observed) and all(similarity(x, y) >= minimum for x, y in zip(observed, ref))
        for ref in references
    )
