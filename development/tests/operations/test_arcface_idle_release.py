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
