"""Short event-only bursts. Keep the chosen pixels, timing and observations together."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import math
import time

from eva.operations.camera_identity import confirmed, plausible

# Seconds from the first shutter. Recognition may still be starting at the second shutter.
PERSON_OFFSETS = (0.7, 2.3)


@dataclass
class Frame:
    data: bytes
    snapshot: object
    label: str
    faces: list
    unknown: list

    def quality(self):
        if len(self.faces) != 1:
            return 0.0
        face = self.faces[0]
        box = face.get("bbox")
        if not box or len(box) != 4:
            return 0.0
        w, h = box[2] - box[0], box[3] - box[1]
        detection, sharp, pose = (float(face.get(k) or 0) for k in ("det_score", "sharpness", "frontal_pose"))
        if not (w > 0 and h > 0 and w*h >= 1400 and .60 <= detection <= 1
                and .42 <= sharp <= 1 and .45 <= pose <= 1):
            return 0.0
        return .35*detection + .25*sharp + .25*pose + .15*min(1.0, math.sqrt(w*h)/140)


def choose(frames):
    """No votes from repeats, an ambiguous group or two people crossing paths."""
    if not frames:
        return None, None
    best = max(frames, key=Frame.quality)
    if len(frames) == 1:
        return best, confirmed(best.faces)
    if any(len(frame.faces) > 1 for frame in frames):
        return replace(best, unknown=[]), None
    candidates = [frame for frame in frames if len(frame.faces) == 1 and plausible(frame.faces[0])]
    if len({(f.faces[0].get("member_id"), f.faces[0].get("person_label")) for f in candidates}) > 1:
        return replace(best, unknown=[]), None
    for frame in sorted(candidates, key=Frame.quality, reverse=True):
        if any(confirmed(frame.faces, other.faces) for other in candidates if other is not frame):
            return frame, frame.faces[0]
        if confirmed(frame.faces):
            return frame, frame.faces[0]
    return best, None


def capture_person(capture, analyze, offsets, stop):
    """One sequential capture stream, one local inference at a time, no background polling."""
    def inspect(raw, snap, label):
        try:
            faces, unknown = analyze(raw)
        except Exception:
            faces, unknown = [], []
        return Frame(raw, snap, label, faces, unknown)

    def stopped():
        return stop is not None and stop.is_set()

    def collect(pool):
        frames = []
        anchor = time.monotonic()
        first_label = None
        seen = set()
        for i, offset in enumerate((0.0, *offsets)):
            wait = anchor + offset - time.monotonic()
            if wait > 0:
                if stop is not None:
                    stop.wait(wait)
                else:
                    time.sleep(wait)
            if stopped():
                return None, None
            try:
                raw, snap, label = capture()
            except Exception:
                continue
            if i == 0:
                anchor = time.monotonic()
            if not raw or raw in seen or (first_label is not None and first_label != label):
                continue
            first_label = label
            seen.add(raw)
            if pool is None:
                return choose([inspect(raw, snap, label)])
            frames.append(pool.submit(inspect, raw, snap, label))
        results = [f.result() for f in frames]
        return (None, None) if stopped() else choose(results)

    if not offsets:
        return collect(None)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-face-burst") as pool:
        return collect(pool)
