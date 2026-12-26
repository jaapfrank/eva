"""One Linux CPU probe on pinned local weights, an empty frame and synthetic landmarks."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import resource
import time

import numpy as np
from PIL import Image

from eva.operations import local_arcface_onnx as face


def resident_mib() -> float:
    return round(int(Path("/proc/self/status").read_text().split("VmRSS:")[1].split()[0]) / 1024, 1)


def synthetic_detection(*args, **kwargs):
    # Exercise alignment and the recognizer without using a person's photograph.
    return [(0.98, np.array([300., 120., 500., 320.]),
             np.array([[355., 196.], [435., 196.], [395., 235.], [363., 273.], [425., 273.]]))]


def measure():
    stream = BytesIO()
    Image.new("RGB", (960, 540), (105, 123, 136)).save(stream, format="PNG")
    data = stream.getvalue()
    models = face.resolve_pinned_buffalo_models()
    if models is None:
        raise RuntimeError("Pinned CPU models unavailable")
    start = time.monotonic()
    engine = face.LocalArcFaceEngine(models)
    if engine.extract_faces(data):
        raise AssertionError("Unexpected detection on empty frame")
    empty_ms = round(1000 * (time.monotonic() - start))
    empty = resident_mib()
    setattr(engine, "_detect_on_pil", synthetic_detection)
    samples = []
    fingerprints = set()
    for _ in range(2):
        before = time.monotonic()
        result, = engine.extract_faces(data)
        samples.append(round(1000 * (time.monotonic() - before)))
        fingerprints.add(hashlib.sha256(np.asarray(result["embedding"]).tobytes()).hexdigest())
    if len(fingerprints) != 1:
        raise AssertionError("Repeated synthetic measurement differed")
    warm = resident_mib()
    time.sleep(5.5)
    return dict(empty_mib=empty, empty_ms=empty_ms, recognition_ms=samples,
                after_pair_mib=warm, after_pause_mib=resident_mib(),
                peak_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                synthetic_output_sha256=fingerprints.pop())


if __name__ == "__main__":
    print(json.dumps(measure()))
