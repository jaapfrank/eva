"""Event-only captures. Only the selected image can be shown, corrected or retained."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from itertools import combinations

from eva.operations.camera_identity import clear_match, confirmed, plausible, quality
from eva.operations.unknown_face_ledger import (
    SAME_PERSON_COSINE,
    _cosine,
    _unit,
    split_unknown_embeddings,
)

# Seconds from the first shutter. Recognition may still be starting at the second shutter.
PERSON_OFFSETS = (0.7, 2.3)
# Conservative veto on counting a recompressed or almost unchanged face twice.
_DUPLICATE_COSINE = .995


@dataclass
class Frame:
    data: bytes = field(repr=False)
    snapshot: object = field(repr=False)
    label: str
    faces: list = field(repr=False)
    unknown: list = field(repr=False)

    def quality(self):
        return quality(self.faces[0]) if len(self.faces) == 1 else 0.0


class LocalObservation:
    """One inference, consumed privately during selection. Never attached to a Frame."""

    __slots__ = ("faces", "unknown", "vector")

    def __init__(self, result):
        faces = list(result.get("faces") or [])
        raw = faces[0].get("_embedding") if len(faces) == 1 else None
        candidates = split_unknown_embeddings(faces)  # removes _embedding from every face
        self.faces = faces
        self.unknown = candidates if result.get("profiles_ready", True) else []
        self.vector = _unit(raw) if isinstance(raw, (tuple, list)) else None
        if raw is not None and self.vector is None:
            self.faces = []


def choose(frames, *, vectors=None, burst=False, legacy_retry=False):
    """Select the best *supporting* photo. A name never migrates to another face."""
    if not frames:
        return None, None
    ranked = sorted(frames, key=Frame.quality, reverse=True)
    best = ranked[0]
    if any(len(frame.faces) > 1 for frame in ranked):
        return replace(best, unknown=[]), None
    if len(ranked) == 1 and not burst:
        return best, confirmed(best.faces)

    vectors = vectors or {}
    usable = [frame for frame in ranked if frame.quality()]
    # Preserve the old single delayed-retry API for a legacy bridge without
    # quality fields. It is not a series and never contributes a supporting vote.
    if not usable:
        legacy = [f for f in ranked if f.faces and isinstance(f.faces[0], dict) and not any(
            key in f.faces[0] for key in ("bbox", "sharpness", "frontal_pose", "det_score"))]
        if (legacy_retry and len(ranked) > 1 and len(legacy) == 1 and confirmed(legacy[0].faces)
                and legacy[0].faces[0]["similarity_ppm"] >= 600_000):
            return legacy[0], legacy[0].faces[0]
        return replace(best, unknown=[]), None

    measured = [vectors[f.data] for f in usable if f.data in vectors]
    if any(_cosine(a, b) < SAME_PERSON_COSINE for a, b in combinations(measured, 2)):
        # Different people crossing the sensor can each have a close match to one profile.
        return replace(best, unknown=[]), None
    candidates = [f for f in usable if plausible(f.faces[0])]
    if not candidates:
        return best, None
    first = candidates[0].faces[0]
    if any(f.faces[0].get(k) != first.get(k) for f in candidates
           for k in ("member_id", "person_label", "role")):
        return replace(best, unknown=[]), None
    for frame, other in combinations(candidates, 2):
        if frame.data == other.data:
            continue
        a, b = vectors.get(frame.data), vectors.get(other.data)
        if (a is None) != (b is None):
            continue
        if a is not None and b is not None and _cosine(a, b) >= _DUPLICATE_COSINE:
            continue
        if confirmed(frame.faces, other.faces):
            selected = frame if clear_match(frame.faces[0]) else other
            return selected, selected.faces[0]
    # An ambiguous match does not turn a different snapshot into an enrolment prompt.
    return replace(best, unknown=[]), None


def capture_person(capture, analyze, offsets, stop):
    """Keep reading the event stream while one local worker compares the faces."""
    def stopped():
        return stop is not None and stop.is_set()

    def inspect(raw, snap, label):
        vector = None
        try:
            if stopped():
                return None
            observation = analyze(raw)
            if isinstance(observation, LocalObservation):
                faces, unknown, vector = observation.faces, observation.unknown, observation.vector
            else:
                faces, unknown = observation
        except Exception:  # noqa: BLE001 - a failed local inference cannot name someone
            faces, unknown = [], []
        return Frame(raw, snap, label, faces, unknown), vector

    def collect(pool):
        jobs = []
        seen = set()
        camera = None
        anchor = time.monotonic()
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
            except StopIteration:
                break
            except Exception:  # noqa: BLE001, S112 - skip one shutter without logging private camera details
                continue
            if i == 0:
                anchor = time.monotonic()
            if stopped():
                return None, None
            if (not isinstance(raw, bytes) or not raw or len(raw) > 2_097_152 or raw in seen
                    or getattr(snap, "data", raw) != raw or not isinstance(label, str)):
                continue
            source = getattr(snap, "entity_id", None)
            if camera is None:
                camera = source, label
            elif source != camera[0] or label != camera[1]:
                continue
            if pool is None:
                observation = inspect(raw, snap, label)
                return (None, None) if stopped() or observation is None else choose([observation[0]])
            seen.add(raw)
            jobs.append(pool.submit(inspect, raw, snap, label))

        outcomes = [job.result() for job in jobs]
        if stopped() or None in outcomes:
            return None, None
        return choose([f for f, _ in outcomes],
                      vectors={f.data: v for f, v in outcomes if v is not None}, burst=True,
                      legacy_retry=len(offsets) == 1 and offsets[0] > 0)

    if not offsets:
        return collect(None)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-face-burst") as pool:
        return collect(pool)
