"""Wake cost regressions, entirely synthetic and without loading acoustic models."""
import io
import os
import random
import struct
from unittest.mock import patch

import pytest

from eva.operations.appliance_fastpath import LocalDutchWakeWordDaemon, _VOSK_WORKER_SCRIPT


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


def test_wake_gain_is_byte_identical_to_scalar_fallback(monkeypatch):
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
        assert normalize(raw, wake_numpy=np) == normalize(raw)
