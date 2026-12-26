"""The ~450 MB ArcFace engine must not stay resident between rare camera events (RAM ceiling, #191)."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from eva.operations import local_arcface_onnx as arc


class _FakeEngine:
    def __init__(self, models: dict[str, Path]) -> None:
        self.busy = 0
        self.last_used = time.monotonic()


def _reset() -> None:
    timer = arc._RELEASE_TIMER
    if timer is not None:
        timer.cancel()
    arc._RELEASE_TIMER = None
    arc._SHARED_ENGINE = None
    arc._SHARED_ENGINE_KEY = ""


def test_shared_engine_is_released_after_idle_but_never_while_busy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    models = {"det_10g.onnx": tmp_path / "det", "w600k_r50.onnx": tmp_path / "rec"}
    monkeypatch.setattr(arc, "resolve_pinned_buffalo_models", lambda root=None: models)
    monkeypatch.setattr(arc, "LocalArcFaceEngine", _FakeEngine)
    monkeypatch.setenv("EVA_FACE_ENGINE_IDLE_S", "1")
    _reset()
    try:
        eng = arc.get_shared_arcface_engine()
        assert eng is not None and arc.get_shared_arcface_engine() is eng
        eng.busy = 1  # a request is still running: the engine must survive the idle window
        time.sleep(2.2)
        assert arc._SHARED_ENGINE is eng
        eng.busy = 0
        eng.last_used = time.monotonic()
        deadline = time.monotonic() + 6.0
        while arc._SHARED_ENGINE is not None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert arc._SHARED_ENGINE is None
        # A later request transparently builds a new engine
        assert arc.get_shared_arcface_engine() is not None
    finally:
        _reset()


def test_idle_window_defaults_and_ignores_bad_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EVA_FACE_ENGINE_IDLE_S", raising=False)
    assert arc._idle_release_seconds() == 120.0
    monkeypatch.setenv("EVA_FACE_ENGINE_IDLE_S", "abc")
    assert arc._idle_release_seconds() == 120.0
    monkeypatch.setenv("EVA_FACE_ENGINE_IDLE_S", "0")
    assert arc._idle_release_seconds() == 1.0


def _lazy_engine(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import hashlib
    import sys

    loads = []
    recognizer = tmp_path / "recognizer"
    recognizer.write_bytes(b"synthetic model")
    monkeypatch.setitem(arc.PINNED_MODEL_HASHES, "w600k_r50.onnx", hashlib.sha256(recognizer.read_bytes()).hexdigest())

    def load(path, **kwargs):
        loads.append(path)
        assert kwargs["providers"] == ["CPUExecutionProvider"]
        return SimpleNamespace(get_inputs=lambda: [SimpleNamespace(name="input")],
                               get_outputs=lambda: [], run=lambda _, data: [data["input"]])

    fake = SimpleNamespace(get_available_providers=lambda: ["CPUExecutionProvider"],
                           SessionOptions=SimpleNamespace, InferenceSession=load)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    engine = arc.LocalArcFaceEngine({"det_10g.onnx": tmp_path / "detector", "w600k_r50.onnx": recognizer})
    return engine, recognizer, loads


def test_detector_only_and_replaced_recognition_file(tmp_path, monkeypatch):
    engine, path, loads = _lazy_engine(tmp_path, monkeypatch)
    assert loads == [str(tmp_path / "detector")]
    path.write_bytes(b"unverified model")
    with pytest.raises(arc.RecognitionUnavailable):
        engine._recognize(object())
    assert len(loads) == 1 and engine._rec is None and engine._rec_timer is None


def test_concurrent_recognition_loads_once_and_only_last_use_counts(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import weakref

    engine, _, loads = _lazy_engine(tmp_path, monkeypatch)
    scheduled = []
    monkeypatch.setattr(engine, "_schedule_recognizer_release", lambda delay: (
        scheduled.append(delay), setattr(engine, "_rec_timer", object())))
    monkeypatch.setattr(arc, "_trim_native_heap", lambda: None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(engine._recognize, range(16))) == list(range(16))
    assert len(loads) == 2 and scheduled == [5.0]
    arc._release_recognizer(weakref.ref(engine))
    assert len(scheduled) == 2 and engine._rec is not None
    engine._rec_used -= 6
    arc._release_recognizer(weakref.ref(engine))
    assert engine._rec is None and engine._rec_timer is None
    assert engine._recognize("next") == "next" and len(loads) == 3


def test_recognizer_not_released_during_inference(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import weakref

    engine, _, _ = _lazy_engine(tmp_path, monkeypatch)
    monkeypatch.setattr(engine, "_schedule_recognizer_release", lambda _: None)
    engine._recognize("first")
    engine._rec_used -= 10
    started, finish = threading.Event(), threading.Event()

    def inference(_, data):
        started.set()
        assert finish.wait(3)
        return [data["input"]]

    engine._rec.run = inference
    with ThreadPoolExecutor(max_workers=2) as pool:
        current = pool.submit(engine._recognize, "second")
        assert started.wait(3)
        release = pool.submit(arc._release_recognizer, weakref.ref(engine))
        try:
            assert not release.done()
        finally:
            finish.set()
        assert current.result() == "second"
        release.result()
    assert engine._rec is not None


def test_unavailable_runtime_does_not_report_no_faces_or_expose_native_error(tmp_path, monkeypatch):
    from eva.operations import local_face_enrollment as enrollment
    import sys

    engine, _, _ = _lazy_engine(tmp_path, monkeypatch)

    def fail(*args, **kwargs):
        raise RuntimeError("sensitive path")

    monkeypatch.setattr(sys.modules["onnxruntime"], "InferenceSession", fail)
    with pytest.raises(arc.RecognitionUnavailable) as failure:
        engine._recognize(object())
    assert "sensitive path" not in str(failure.value)
    assert engine._rec is None and engine._rec_timer is None
    monkeypatch.setattr(engine, "extract_faces", engine._recognize)
    monkeypatch.setattr(enrollment, "get_shared_arcface_engine", lambda root: engine)
    store = object.__new__(enrollment.LocalFaceEnrollmentStore)
    store.model_root = tmp_path
    for analyze in (store.analyze_image_bytes, store.analyze_image_bytes_with_embeddings):
        assert analyze(b"test") == {"models_ready": False, "faces": []}


@pytest.mark.parametrize("changed", ["st_atime_ns", "st_ctime_ns", "st_ino"])
def test_reload_distinguishes_access_from_file_replacement(tmp_path, monkeypatch, changed):
    from types import SimpleNamespace
    engine, path, _ = _lazy_engine(tmp_path, monkeypatch)
    original = path.stat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_atime_ns")
    attrs = {k: getattr(original, k) for k in fields}
    modified = {**attrs, changed: attrs[changed] + 1}
    stats = iter((SimpleNamespace(**attrs), SimpleNamespace(**modified)))
    monkeypatch.setattr(engine, "_rec_path", SimpleNamespace(stat=lambda: next(stats)))
    monkeypatch.setattr(arc, "_sha256_file", lambda _: arc.PINNED_MODEL_HASHES["w600k_r50.onnx"])
    monkeypatch.setattr(engine, "_schedule_recognizer_release", lambda _: None)
    if changed == "st_atime_ns":
        assert engine._recognize("ok") == "ok"
    else:
        with pytest.raises(arc.RecognitionUnavailable):
            engine._recognize("blocked")
        assert engine._rec is None
