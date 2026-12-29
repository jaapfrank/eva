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
    from eva.operations.native_rust_bridge import native_whisper_input

    if native_whisper_input(bytes(4)) is None:
        pytest.skip("requires native Whisper conversion")
    monkeypatch.setattr("sys.argv", ["worker"])
    scope = {}
    exec(_VOSK_WORKER_SCRIPT.split("whisper_model = None", 1)[0], scope)
    for peak in (1, 319, 320, 899, 900, 3499, 3500, 3501, 12001, 17999, 18000, 32767, 32768):
        raw = struct.pack("<4h", -peak, -min(137, peak), min(79, peak), min(peak, 32767))
        for clip in (raw, raw + b"x"):
            reference, expected = scope["_normalize_far_field_pcm16"](clip)
            converted = native_whisper_input(clip)
            assert converted is not None
            values, original = converted
            assert original == expected
            assert list(values) == [v / 32768 for v in struct.unpack("<4h", reference[:8])]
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
