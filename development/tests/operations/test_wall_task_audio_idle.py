"""The wall loader must drop its native handles before returning free pages."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock
import weakref

from eva.application import holostage
from eva.operations import sherpa_speaker_bridge as sherpa, wall_task_audio as wall


def test_wall_idle_releases_model_outside_lock(monkeypatch, tmp_path):
    class Model:
        pass

    refs = []
    monkeypatch.setattr(holostage, "HoloStageManager", lambda _: SimpleNamespace(
        biometrics=SimpleNamespace(speaker=SimpleNamespace(prepare_models=lambda: None))))
    monkeypatch.setattr(wall, "import_module", lambda _: SimpleNamespace(SetLogLevel=lambda _: None))
    monkeypatch.setattr(wall, "_model", None)
    monkeypatch.setattr(wall, "_loading", tmp_path)
    monkeypatch.setattr(wall, "_last_use", 0.0)
    lock = threading.Lock()
    condition = threading.Condition(lock)
    monkeypatch.setattr(wall, "_LOCK", condition)
    now = 0.0
    monkeypatch.setattr(wall, "time", SimpleNamespace(monotonic=lambda: now))

    def load(*_):
        model = Model()
        refs.append(weakref.ref(model))
        return model

    def wait(delay):
        nonlocal now
        assert delay == 60.0 and wall._model == (tmp_path, refs[0]())
        now += delay

    trimmed = []

    def trim():
        assert not lock.locked()
        assert wall._model is None and refs[0]() is None
        trimmed.append(True)

    monkeypatch.setattr(wall, "_wall_model", load)
    monkeypatch.setattr(condition, "wait", wait)
    monkeypatch.setattr(wall, "trim_native_heap", trim)
    wall._load(tmp_path, SimpleNamespace(_model_providers_dir=lambda: tmp_path))
    assert trimmed == [True] and wall._loading is None


def test_speaker_reuse_postpones_idle_eviction(monkeypatch, tmp_path):
    now = 0.0
    active = Mock()
    assets = (tmp_path, tmp_path / "model")
    cache = {f"{assets[0]}:{assets[1]}": active}
    monkeypatch.setattr(sherpa, "_EXTRACTOR_CACHE", cache)
    monkeypatch.setattr(sherpa, "_VAD_CACHE", {"idle": object()})
    monkeypatch.setattr(sherpa, "_deadline", 0.0)
    monkeypatch.setattr(sherpa, "_reaper", None)
    monkeypatch.setattr(sherpa, "monotonic", lambda: now)
    timer = Mock()
    monkeypatch.setattr(sherpa, "threading", SimpleNamespace(Timer=timer))
    trim = Mock()
    monkeypatch.setattr(sherpa, "trim_native_heap", trim)

    for now in (0.0, 55.0):
        assert sherpa._model(assets, sherpa.SherpaSpeakerExtractor, sherpa._EXTRACTOR_CACHE) is active
    assert timer.call_count == 1

    def expire():
        (delay, callback), options = timer.call_args
        callback(**options["kwargs"])
        return delay

    now = 60.0
    assert expire() == 60.0
    assert cache and sherpa._VAD_CACHE
    trim.assert_not_called()
    now = 115.0
    assert expire() == 55.0
    assert not cache and not sherpa._VAD_CACHE and sherpa._reaper is None
    active.close.assert_not_called()
    trim.assert_called_once_with()
