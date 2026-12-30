"""Event-only captures. Only the selected image can be shown, corrected or retained."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from eva.adapters.local_tokenizer import native_text

from eva.operations.camera_identity import quality
from eva.operations.unknown_face_ledger import SAME_PERSON_COSINE, split_unknown_embeddings

# Seconds from the first shutter. Recognition may still be starting at the second shutter.
PERSON_OFFSETS = (0.7, 2.3)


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
        self.faces, self.unknown, self.vector = native_text().camera_local_observation(result, split_unknown_embeddings)


def choose(frames, *, vectors=None, burst=False):
    """Return only the image that actually supports the selected candidate."""
    return native_text().camera_choose(frames or (), vectors or {}, burst, SAME_PERSON_COSINE)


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
            selected = native_text().camera_shutter(raw, snap, label, seen, camera)
            if selected is None:
                continue
            camera = selected
            if pool is None:
                observation = inspect(raw, snap, label)
                return (None, None) if stopped() or observation is None else choose([observation[0]])
            jobs.append(pool.submit(inspect, raw, snap, label))

        outcomes = [job.result() for job in jobs]
        if stopped() or None in outcomes:
            return None, None
        return choose([f for f, _ in outcomes],
                      vectors={f.data: v for f, v in outcomes if v is not None}, burst=True)

    if not offsets:
        return collect(None)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-face-burst") as pool:
        return collect(pool)
