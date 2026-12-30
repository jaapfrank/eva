"""Wake cost regressions, entirely synthetic and without loading acoustic models."""
import io
import os
import random
import struct
from unittest.mock import patch

import pytest

from eva.operations.appliance_fastpath import LocalDutchWakeWordDaemon, _VOSK_WORKER_SCRIPT


def test_display_loads_legacy_whisper_only_on_demand_and_releases_it(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from eva.operations.appliance_setup import ApplianceSetupService

    monkeypatch.setenv("EVA_WALL_WHISPER_MODEL", "local-fixture")
    with patch("threading.Thread.start"), patch.object(
        ApplianceSetupService, "_ensure_runtime_contracts_synced", return_value=False
    ):
        service = ApplianceSetupService(
            workspace=tmp_path / "workspace", runtime_root=tmp_path / "runtime",
            repo_root=tmp_path, codex_auth_file=tmp_path / "auth.json",
        )
    daemon = service._wake_daemon
    assert not daemon._keep_stt_ready and daemon._stt_proc is None
    proc = Mock()
    proc.poll.return_value = None
    with patch.object(daemon, "_spawn_python_worker_locked", return_value=(proc, "fake")), \
            patch("threading.Thread") as bg:
        assert daemon._ensure_stt_worker_locked() is proc
        reap = bg.call_args.kwargs["target"]
    daemon._stt_last_used_mono -= daemon.STT_IDLE_REAP_SECONDS + 1
    with patch("time.sleep", side_effect=[None]), patch.object(daemon, "_terminate_proc") as stop:
        reap()
    stop.assert_called_once_with(proc)
    assert daemon._stt_proc is None


def test_worker_limits_only_its_own_blas_pool(tmp_path, monkeypatch):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "24")
    monkeypatch.setenv("EVA_WALL_WHISPER_MODEL", "local-model")
    monkeypatch.setenv("OMP_NUM_THREADS", "3")
    with patch("importlib.util.find_spec", return_value=object()), patch("subprocess.Popen") as popen:
        popen.return_value.stdout = io.StringIO('{"ready":true,"engine":"faster-whisper-cuda"}\n')
        proc, engine = daemon._spawn_python_worker_locked()
        assert proc is popen.return_value and engine == "faster-whisper-cuda"
        child = popen.call_args.kwargs["env"]
    assert child["OPENBLAS_NUM_THREADS"] == "1"
    assert child["EVA_WALL_WHISPER_MODEL"] == "local-model"
    assert child["OMP_NUM_THREADS"] == "3"
    assert os.environ["OPENBLAS_NUM_THREADS"] == "24"


def test_wake_gain_is_byte_identical_to_numpy_reference(monkeypatch):
    np = pytest.importorskip("numpy")
    monkeypatch.setattr("sys.argv", ["worker"])
    scope = {}
    exec(_VOSK_WORKER_SCRIPT.split("whisper_model = None", 1)[0], scope)
    normalize = scope["_normalize_far_field_pcm16"]
    rng = random.Random(72)
    clips = [b"", b"\0", b"\xff\xff", bytes(8000), struct.pack("<hh", -32768, 32767)]
    for peak in (1, 319, 320, 899, 900, 3499, 3500, 3501, 12001, 17999, 18000, 32767):
        samples = [peak, -peak] + [rng.randint(-peak, peak) for _ in range(4096)]
        clip = struct.pack(f"<{len(samples)}h", *samples)
        clips.extend((clip, clip + b"\x7f"))
    for raw in clips:
        count = len(raw) // 2
        if count < 2:
            assert normalize(raw) == (raw, 0)
            continue
        values = np.frombuffer(raw, dtype="<i2", count=count).astype(np.float64)
        peak = int(np.abs(values).max())
        expected = raw
        if 320 <= peak < 18000:
            expected = (values * min(6.0, 21000 / peak)).astype("<i2").tobytes()
        assert normalize(raw) == (expected, peak)


def test_whisper_inputs_match_scalar_normalization_at_every_boundary(monkeypatch):
    monkeypatch.setattr("sys.argv", ["worker"])
    scope = {}
    exec(_VOSK_WORKER_SCRIPT.split("whisper_model = None", 1)[0], scope)
    native_whisper_input = scope["_whisper_input"]
    for peak in (1, 319, 320, 899, 900, 3499, 3500, 3501, 12001, 17999, 18000, 32767, 32768):
        raw = struct.pack("<4h", -peak, -min(137, peak), min(79, peak), min(peak, 32767))
        for clip in (raw, raw + b"x"):
            reference, expected = scope["_normalize_far_field_pcm16"](clip)
            converted = native_whisper_input(clip)
            assert converted is not None
            values, original = converted
            assert original == expected
            assert isinstance(values, bytearray)
            assert list(memoryview(values).cast("f")) == [v / 32768 for v in struct.unpack("<4h", reference[:8])]
    assert native_whisper_input(bytes(3)) is None
    assert native_whisper_input(bytes(640_002)) is None


@pytest.mark.parametrize("available", [True, False])
def test_second_recognizer_is_lazy_and_loaded_at_most_once(tmp_path, monkeypatch, available):
    import json
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock

    (tmp_path / "conf").mkdir()
    load = Mock(side_effect=None if available else OSError("model missing"))
    pair = Mock()
    pair.FinalResult.return_value = json.dumps({"result": [
        {"word": "hey", "start": 0.1}, {"word": "eva", "end": 0.8, "conf": 0.91},
    ]})
    monkeypatch.setitem(sys.modules, "vosk", SimpleNamespace(
        Model=load, SetLogLevel=Mock(), KaldiRecognizer=Mock(return_value=pair),
    ))
    from typing import Any
    scope: dict[str, Any] = dict(os=os, json=json, whisper_model=object(), vosk_model_path=str(tmp_path))
    code = _VOSK_WORKER_SCRIPT.split("# Optional Dutch pronunciation check", 1)[1]
    exec(code.split("\n", 1)[1].split("rec_gram = None", 1)[0], scope)
    load.assert_not_called()
    for _ in range(2):
        assert scope["acoustic_pair"](bytes(1600)) is available
    load.assert_called_once_with(str(tmp_path))


def test_opt_in_warm_cpu_speech_shares_one_worker_with_wake(tmp_path, monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv("EVA_WARM_LOCAL_STT", "1")
    proc = Mock()
    proc.poll.return_value = None
    with patch("threading.Thread.start"), patch("time.sleep"):
        daemon = LocalDutchWakeWordDaemon(tmp_path, auto_warm=True)
        with patch.object(daemon, "_spawn_python_worker_locked", return_value=(proc, "cpu")) as spawn:
            daemon._warm_background()
            assert daemon._ensure_worker_locked() is daemon._ensure_stt_worker_locked() is proc
            spawn.assert_called_once()
        with patch.object(daemon, "_terminate_proc"):
            daemon.close()


def test_cpu_wake_first_shares_transcriber_until_last_response(tmp_path, monkeypatch):
    from unittest.mock import Mock

    daemon = LocalDutchWakeWordDaemon(tmp_path)
    proc = Mock()
    proc.poll.return_value = None
    proc.stdout.readline.return_value = '{"ok":true,"full_text":"ja"}'
    monkeypatch.setattr(daemon, "_rust_assets_ready", lambda: False)
    with patch.object(daemon, "_spawn_python_worker_locked", return_value=(proc, "cpu")) as spawn, \
            patch.object(daemon, "_ensure_reaper_locked"), patch("time.monotonic", return_value=10) as clock:
        with daemon._lock:
            assert daemon._ensure_worker_locked() is daemon._ensure_stt_worker_locked() is proc
            spawn.assert_called_once()
            clock.return_value += daemon.STT_IDLE_REAP_SECONDS + 1
            assert daemon._exchange_locked(proc, {}) == {"ok": True, "full_text": "ja"}

        def advance(timeout):
            assert timeout == daemon.STT_IDLE_REAP_SECONDS
            clock.return_value += timeout

        with patch.object(daemon._lock, "wait", side_effect=advance), patch.object(daemon, "_terminate_proc") as stop:
            daemon._reap_loop()
            stop.assert_called_once_with(proc)
    assert daemon._stt_proc is daemon._proc is None
    assert not daemon._reaper_running


@pytest.mark.parametrize("reply", ["", "invalid", "[]"])
def test_failed_shared_worker_releases_both_pipes(tmp_path, reply):
    from unittest.mock import Mock

    daemon = LocalDutchWakeWordDaemon(tmp_path)
    proc = Mock(stdin=io.StringIO(), stdout=io.StringIO(reply))
    proc.poll.return_value = 1
    daemon._stt_proc = proc
    with daemon._lock:
        assert daemon._exchange_locked(proc, {}) is None
    assert daemon._stt_proc is None
    assert proc.stdin.closed and proc.stdout.closed
    proc.wait.assert_called_once()


def test_malformed_startup_cannot_leave_recognizer_running(tmp_path):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    with patch("subprocess.Popen") as popen, patch.object(daemon, "_terminate_proc") as stop:
        popen.return_value.stdout = io.StringIO("invalid")
        assert daemon._start_worker(["offline"], "cpu") == (None, "")
        stop.assert_called_once_with(popen.return_value)


def test_closed_daemon_refuses_queued_wake_and_stt(tmp_path):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    daemon.close()
    with daemon._lock, patch.object(daemon, "_start_worker") as start, \
            patch.object(daemon, "_spawn_python_worker_locked") as spawn:
        assert daemon._ensure_worker_locked() is None
        assert daemon._ensure_stt_worker_locked() is None
        start.assert_not_called()
        spawn.assert_not_called()


@pytest.mark.parametrize("phase", ["startup", "write", "read"])
def test_worker_deadline_reaps_stalled_process_and_permits_recovery(tmp_path, phase):
    import sys
    import time

    daemon = LocalDutchWakeWordDaemon(tmp_path)
    daemon.REPLY_TIMEOUT_SECONDS = 0.15
    ready = """print('{"ready":true}', flush=True)"""
    script = "import time; time.sleep(8)"
    if phase == "startup":
        daemon.START_TIMEOUT_SECONDS = 0.15
    else:
        script = ready + "; " + script
    with daemon._lock, patch.object(daemon, "_terminate_proc", wraps=daemon._terminate_proc) as stop:
        started = time.monotonic()
        stalled, _ = daemon._start_worker([sys.executable, "-c", script], "test")
        if phase == "startup":
            assert stalled is None
            assert stop.call_args is not None
            stalled = stop.call_args.args[0]
        else:
            assert stalled is not None
            daemon._stt_proc = stalled
            payload = {"pcm_b64": "x" * (800_000 if phase == "write" else 4)}
            assert daemon._exchange_locked(stalled, payload) is None
        assert time.monotonic() - started < 6
        assert stalled is not None and stalled.poll() is not None
        assert stalled.stdin is not None and stalled.stdin.closed
        assert stalled.stdout is not None and stalled.stdout.closed
        assert daemon._stt_proc is None

        daemon.START_TIMEOUT_SECONDS = daemon.REPLY_TIMEOUT_SECONDS = 5
        echo = ready + "; print(input(), flush=True)"
        proc, _ = daemon._start_worker([sys.executable, "-c", echo], "test")
        assert proc is not None
        try:
            assert daemon._exchange_locked(proc, {"ok": True}) == {"ok": True}
        finally:
            daemon._terminate_proc(proc)


def test_prewarmed_decoder_reaps_on_its_own_deadline_and_restarts_with_complete_input(tmp_path, monkeypatch):
    """Use a real isolated pipe worker. Production startup may outlast the idle interval."""
    import base64
    import sys
    import time

    monkeypatch.setenv("EVA_WARM_LOCAL_STT", "1")
    monkeypatch.setenv("EVA_LOCAL_STT_IDLE_SECONDS", "30")
    with patch("threading.Thread.start"):
        daemon = LocalDutchWakeWordDaemon(tmp_path, auto_warm=True)
    assert daemon.STT_IDLE_REAP_SECONDS == 30 and not daemon._keep_stt_ready
    clip = base64.b64encode(struct.pack("<h", 4096) * 16000).decode()
    script = """
import base64,json,struct,sys,time
expected = base64.b64encode(struct.pack("<h", 4096) * 16000).decode()
time.sleep(0.35)
print('{"ready":true}', flush=True)
for line in sys.stdin:
    if json.loads(line).get('pcm_b64') != expected:
        raise RuntimeError("truncated")
    time.sleep(0.35)
    print(json.dumps({"ok": True, "full_text": "Zet het licht niet aan."}), flush=True)
"""
    workers = []

    def spawn():
        proc, engine = daemon._start_worker([sys.executable, "-c", script], "fixture")
        assert proc is not None
        workers.append(proc)
        return proc, engine

    monkeypatch.setattr(daemon, "_spawn_python_worker_locked", spawn)
    monkeypatch.setattr(daemon, "_rust_assets_ready", lambda: False)
    daemon.STT_IDLE_REAP_SECONDS = .3
    try:
        with patch("time.sleep"):
            daemon._warm_background()
        assert daemon.transcribe_pcm16_b64(clip)["transcript"] == "Zet het licht niet aan."
        assert len(workers) == 1
        first = workers[0]
        deadline = time.monotonic() + 5
        while not first.stdout.closed and time.monotonic() < deadline:
            time.sleep(.025)
        assert first.poll() is not None and first.stdin.closed and first.stdout.closed
        assert daemon.transcribe_pcm16_b64(clip)["transcript"] == "Zet het licht niet aan."
        assert len(workers) == 2 and workers[1].pid != first.pid
    finally:
        daemon.close()


@pytest.mark.parametrize("setting", [None, "", "0", "-1", "invalid", "nan", "86401"])
def test_explicit_permanent_preload_has_to_opt_in_to_eviction(tmp_path, monkeypatch, setting):
    monkeypatch.setenv("EVA_WARM_LOCAL_STT", "1")
    if setting is None:
        monkeypatch.delenv("EVA_LOCAL_STT_IDLE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("EVA_LOCAL_STT_IDLE_SECONDS", setting)
    with patch("threading.Thread.start"):
        daemon = LocalDutchWakeWordDaemon(tmp_path, auto_warm=True)
    assert daemon._keep_stt_ready and daemon._prewarm_stt


@pytest.mark.parametrize("cached", [True, False])
def test_model_restart_uses_offline_snapshot_before_network(tmp_path, monkeypatch, cached):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock

    load = Mock(side_effect=[object()] if cached else [FileNotFoundError(), object()])
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=load))
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    monkeypatch.delenv("EVA_WALL_WHISPER_MODEL", raising=False)
    monkeypatch.setattr(sys, "argv", ["worker", "", str(tmp_path)])
    scope = {}
    exec(_VOSK_WORKER_SCRIPT.split("# Optional Dutch pronunciation check", 1)[0], scope)
    assert scope["engine_name"] == "faster-whisper-base"
    assert [kw.get("local_files_only", False) for _, kw in load.call_args_list] == ([True] if cached else [True, False])


def test_transcribing_digital_silence_never_launches_decoder(tmp_path):
    import base64

    daemon = LocalDutchWakeWordDaemon(tmp_path)
    with patch.object(daemon, "_spawn_python_worker_locked") as spawn:
        result = daemon.transcribe_pcm16_b64(base64.b64encode(bytes(32000)).decode())
    assert result["ok"] and not result["transcript"]
    spawn.assert_not_called()


def test_acoustic_evidence_never_discards_negation_and_drops_noise():
    import base64
    import json
    from types import SimpleNamespace
    from eva.adapters.local_tokenizer import native_text

    native = native_text()
    pcm = b"\x01\x10" * 8000
    payload = json.dumps({"pcm_b64": base64.b64encode(pcm).decode(), "mode": "transcribe",
                          "language": "NL", "check_pair": True, "initial_prompt": " "})
    assert native.decoder_input(payload) == (pcm, True, True, "nl", "")
    segments = [SimpleNamespace(text="Hé Eva, doe", avg_logprob=-1.45), SimpleNamespace(text=" dit niet."),
                SimpleNamespace(text="ruis", no_speech_prob=.73), SimpleNamespace(text="echo", avg_logprob=-1.46)]
    assert native.whisper_text(iter(segments)) == "Hé Eva, doe dit niet."
    assert native.preview_audio_valid(base64.b64encode(pcm).decode())
    for bad in (bytes(len(pcm)), pcm[:-1], pcm + b"\x01"):
        assert not native.preview_audio_valid(base64.b64encode(bad).decode())


def test_native_wake_keeps_running_after_idle_transcriber_stops(tmp_path, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setenv("EVA_WARM_LOCAL_STT", "1")
    monkeypatch.setenv("EVA_LOCAL_STT_IDLE_SECONDS", "30")
    with patch("threading.Thread.start"):
        daemon = LocalDutchWakeWordDaemon(tmp_path, auto_warm=True)
    wake, speech = Mock(), Mock()
    wake.poll.return_value = speech.poll.return_value = None
    daemon._proc = wake
    daemon._stt_proc = speech
    daemon._last_used_mono = 109.0
    daemon._stt_last_used_mono = 80.0
    retired = []

    def advance(timeout):
        assert timeout == daemon.IDLE_REAP_SECONDS - 1
        assert daemon._proc is wake and daemon._stt_proc is None
        daemon._proc = None

    with patch("time.monotonic", return_value=110.0), patch.object(daemon._lock, "wait", side_effect=advance), \
            patch.object(daemon, "_terminate_proc", side_effect=retired.append):
        daemon._reap_loop()
    assert retired == [speech]


@pytest.mark.parametrize("method,full", [("check_pcm16_b64", False), ("transcribe_pcm16_b64", True)])
def test_folded_pcm_uses_canonical_worker_frame(tmp_path, monkeypatch, method, full):
    """The host accepts MIME-wrapped base64. The strict decoder must see the same full PCM."""
    import base64
    import json
    from types import SimpleNamespace
    from eva.adapters.local_tokenizer import native_text

    pcm = struct.pack("<hh", 1401, -1401) * 1024
    canonical = base64.b64encode(pcm).decode("ascii")
    folded = "\r\n".join(canonical[i:i + 76] for i in range(0, len(canonical), 76))
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    proc = SimpleNamespace(stdin=object(), stdout=object())
    monkeypatch.setattr(daemon, "_ensure_worker_locked", lambda: proc)
    monkeypatch.setattr(daemon, "_ensure_stt_worker_locked", lambda: proc)
    received = []

    def exchange(worker, request):
        assert worker is proc
        assert request["pcm_b64"] == canonical
        raw, mode, *_ = native_text().decoder_input(json.dumps(request))
        received.append((raw, mode))
        return {"ok": True, "full_text": "Eva doe het licht niet uit"}

    monkeypatch.setattr(daemon, "_exchange_locked", exchange)
    result = getattr(daemon, method)(folded)
    assert result["ok"]
    assert received == [(pcm, full)]


def test_speech_model_eviction_keeps_in_use_handle_and_releases_last_owner(monkeypatch, tmp_path):
    import ctypes
    import gc
    from unittest.mock import Mock
    from weakref import WeakValueDictionary
    from eva.operations import sherpa_speaker_bridge as bridge

    api = Mock()
    def load(extractor):
        extractor._api = api
        extractor._extractor = ctypes.c_void_p(42)

    monkeypatch.setattr(bridge.SherpaSpeakerExtractor, "_init_c_api", load)
    monkeypatch.setattr(bridge, "_LIVE_MODELS", WeakValueDictionary())
    monkeypatch.setattr(bridge, "_EXTRACTOR_CACHE", {})
    monkeypatch.setattr(bridge, "_VAD_CACHE", {})
    def acquire(name):
        return bridge._model((tmp_path, tmp_path / name), bridge.SherpaSpeakerExtractor, bridge._EXTRACTOR_CACHE)

    first = acquire("first")
    assert first is not None
    second = acquire("second")
    assert second is not None and second is not first
    assert len(bridge._EXTRACTOR_CACHE) == 1
    assert acquire("first") is first
    bridge.release_speech_models()
    assert not bridge._EXTRACTOR_CACHE and acquire("first") is first
    api.SherpaOnnxDestroySpeakerEmbeddingExtractor.assert_not_called()
    second.close()
    second.close()
    assert second.extract_pcm16(bytes(6400)) is None
    assert api.SherpaOnnxDestroySpeakerEmbeddingExtractor.call_count == 1
    del first
    gc.collect()
    assert api.SherpaOnnxDestroySpeakerEmbeddingExtractor.call_count == 1
    bridge.release_speech_models()
    gc.collect()
    assert api.SherpaOnnxDestroySpeakerEmbeddingExtractor.call_count == 2


def test_speech_hint_cannot_create_or_download_missing_assets(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock

    daemon = LocalDutchWakeWordDaemon(tmp_path)
    monkeypatch.delenv("EVA_WALL_WHISPER_MODEL", raising=False)
    with patch.object(daemon, "_start_worker") as start, patch.object(daemon, "_ensure_model_async_if_missing") as install:
        for whisper in (None, object()):
            with patch("importlib.util.find_spec", return_value=whisper):
                assert daemon._spawn_python_worker_locked(prepare=True) == (None, "")
        start.assert_not_called()
        install.assert_not_called()
    assert not daemon.wake_dir.exists()
    load = Mock(side_effect=FileNotFoundError())
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=load))
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    monkeypatch.setattr(sys, "argv", ["worker", "", str(tmp_path), "prepare"])
    with pytest.raises(SystemExit):
        exec(_VOSK_WORKER_SCRIPT.split("# Optional Dutch pronunciation check", 1)[0], {})
    load.assert_called_once()
    assert load.call_args.kwargs["local_files_only"] is True
