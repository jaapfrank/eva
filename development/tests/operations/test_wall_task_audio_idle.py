"""The wall loader must drop its native handles before returning free pages."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock
import weakref

import pytest

from eva.application import holostage
from eva.operations import sherpa_speaker_bridge as sherpa, wall_task_audio as wall


@pytest.fixture(autouse=True)
def isolate_speaker_clock(monkeypatch):
    monkeypatch.setattr(wall, "_speaker_requested_at", None)


def test_standby_starts_both_local_loaders_once_before_the_worker_lookup(monkeypatch, tmp_path):
    from eva.operations.voice_core_session import prepare_standby

    (tmp_path / "conf").mkdir()
    manager = Mock()
    monkeypatch.setattr(holostage, "HoloStageManager", lambda _: manager)
    monkeypatch.setattr("eva.operations.display_speech.configured", lambda: True)
    monkeypatch.setattr(wall, "_model", None)
    monkeypatch.setattr(wall, "_loading", None)
    monkeypatch.setattr(wall, "_failed", None)
    monkeypatch.setattr(wall, "_model_path", lambda _: tmp_path)
    jobs = []

    def thread(*, target, args, **_):
        return SimpleNamespace(start=lambda: jobs.append((target, args)))

    def worker(*_, **kwargs):
        assert kwargs["target_count"] == 1
        assert jobs == [(wall._load, (tmp_path,)), (wall._prepare_speaker, (service,))]
        assert wall._loading == tmp_path

    monkeypatch.setattr(wall, "threading", SimpleNamespace(Thread=thread))
    service = SimpleNamespace(
        _load_state=lambda: {}, runtime_root=tmp_path, dry_run_apply=False,
        codex_auth_file=SimpleNamespace(is_file=lambda: True), _model_providers_dir=lambda: tmp_path,
        _realtime_hub=SimpleNamespace(warm_standby_async=worker),
    )
    assert prepare_standby(service)["ok"]
    # A simultaneous WebRTC offer reuses both outstanding loads.
    assert wall.warm(service)
    assert len(jobs) == 2
    prepare = manager.biometrics.speaker.prepare_models
    prepare.assert_not_called()
    target, args = jobs[1]
    target(*args)
    prepare.assert_called_once_with()


def test_idle_tap_reuses_the_dutch_model_and_only_refreshes_speaker_loading(monkeypatch, tmp_path):
    jobs = []
    service = object()
    model = (tmp_path, object())
    monkeypatch.setattr(wall, "_model", model)
    monkeypatch.setattr(wall, "_model_path", lambda _: tmp_path)
    monkeypatch.setattr(wall, "_last_use", 2.0)
    monkeypatch.setattr(wall, "time", SimpleNamespace(monotonic=lambda: 71.5))
    monkeypatch.setattr(wall, "threading", SimpleNamespace(Thread=lambda **kw: SimpleNamespace(
        start=lambda: jobs.append((kw["target"], kw["args"])))))
    assert wall.warm(service)
    assert wall.warm(service)
    assert wall._model is model and wall._last_use == 71.5
    assert jobs == [(wall._prepare_speaker, (service,))]


def test_silent_open_does_not_postpone_speaker_preparation(monkeypatch, tmp_path):
    (tmp_path / "conf").mkdir()
    jobs = []
    now = 0.0
    service = object()
    monkeypatch.setattr(wall, "_model_path", lambda _: tmp_path)
    monkeypatch.setattr(wall, "_model", None)
    monkeypatch.setattr(wall, "_loading", None)
    monkeypatch.setattr(wall, "_last_use", now)
    monkeypatch.setattr(wall, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(wall, "threading", SimpleNamespace(Thread=lambda **kw: SimpleNamespace(
        start=lambda: jobs.append(kw["target"]))))
    assert wall.warm(service)
    assert jobs == [wall._load, wall._prepare_speaker]
    wall._model, wall._loading = (tmp_path, object()), None

    # A connection without a speaker sample only touches the Dutch model.
    now = 40.0
    assert wall.warm(service) and wall._last_use == now
    assert len(jobs) == 2
    now = 69.5
    assert wall.warm(service) and wall.warm(service)
    assert jobs == [wall._load, wall._prepare_speaker, wall._prepare_speaker]


def test_wall_idle_releases_model_outside_lock(monkeypatch, tmp_path):
    class Model:
        pass

    refs = []

    def allocate(*_):
        assert not lock.locked()
        handle = Model()
        refs.append(weakref.ref(handle))
        return handle

    monkeypatch.setattr(wall, "import_module", lambda _: SimpleNamespace(SetLogLevel=lambda _: None, KaldiRecognizer=allocate))
    monkeypatch.setattr(wall, "_model", None)
    monkeypatch.setattr(wall, "_loading", tmp_path)
    monkeypatch.setattr(wall, "_last_use", 0.0)
    lock = threading.Lock()
    condition = threading.Condition(lock)
    monkeypatch.setattr(wall, "_LOCK", condition)
    now = 0.0
    monkeypatch.setattr(wall, "time", SimpleNamespace(monotonic=lambda: now))

    def wait(delay):
        nonlocal now
        assert delay == 900.0 and wall._model == (tmp_path, refs[0]())
        assert wall._first_decoder is refs[1]() and wall._first_decoder is not None
        now += delay

    trimmed = []

    def trim():
        assert not lock.locked()
        assert wall._model is None and wall._first_decoder is None
        assert len(refs) == 2 and all(ref() is None for ref in refs)
        trimmed.append(True)

    monkeypatch.setattr(wall, "_wall_model", allocate)
    monkeypatch.setattr(condition, "wait", wait)
    monkeypatch.setattr(wall, "trim_native_heap", trim)
    wall._load(tmp_path)
    assert trimmed == [True] and wall._loading is None


@pytest.mark.parametrize("fail_first", [False, True])
def test_prepared_decoder_is_unused_until_claimed_and_never_recycled(monkeypatch, tmp_path, fail_first):
    model = object()
    first, second = Mock(), Mock()
    new_decoder = Mock(side_effect=([RuntimeError()] if fail_first else []) + [first, second])
    vosk = SimpleNamespace(SetLogLevel=Mock(), KaldiRecognizer=new_decoder)
    service = object()
    monkeypatch.setattr(wall, "import_module", lambda _: vosk)
    monkeypatch.setattr(wall, "_model_path", lambda _: tmp_path)
    monkeypatch.setattr(wall, "_wall_model", lambda *_: model)
    monkeypatch.setattr(wall, "_clips", {})
    timer = Mock()
    monkeypatch.setattr(wall, "threading", SimpleNamespace(Timer=timer))
    monkeypatch.setattr(wall, "trim_native_heap", Mock())
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(wall, "time", SimpleNamespace(monotonic=lambda: clock.now))
    condition = threading.Condition()
    monkeypatch.setattr(wall, "_LOCK", condition)

    def wait(delay):
        assert not wall._clips
        timer.assert_not_called()
        new_decoder.assert_called_once_with(model, 16000)
        assert not first.mock_calls
        turns = object()
        clip = wall._start(service, turns, "local_1")
        assert clip and clip.recognizer is first
        assert new_decoder.call_count == 1 + fail_first
        assert wall._first_decoder is None
        wall.discard(turns)
        other = wall._start(service, turns, "local_2")
        assert other and other.recognizer is second
        wall.discard(turns)
        clock.now += delay

    monkeypatch.setattr(condition, "wait", wait)
    wall._load(tmp_path)
    assert wall._model is None and wall._first_decoder is None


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
