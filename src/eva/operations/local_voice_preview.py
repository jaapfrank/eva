"""Optional local speech hints for the muted reader. No turn or action authority."""
from __future__ import annotations

import base64
from importlib import import_module, util
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

_GATE = threading.Lock()
_PROCESS: subprocess.Popen | None = None
_RETRY = 0.0
_MAX_BYTES = 4 * 16000 * 2


def _serve(model_path: str) -> None:
    # Separate process so an unavailable driver cannot take down the display.
    # No microphone files, network downloads or transcript logging.
    import numpy as np
    # CUDA preview is an optional installation, independent of the normal voice path.
    whisper = import_module("faster_whisper")
    model = whisper.WhisperModel(model_path, device="cuda", compute_type="float16", local_files_only=True)
    list(model.transcribe(np.zeros(16000, dtype=np.float32), language="nl", beam_size=1,
                          temperature=0, max_new_tokens=5)[0])
    print("ready", flush=True)
    while select.select([sys.stdin], [], [], 35)[0]:
        line = sys.stdin.buffer.readline(2 * _MAX_BYTES)
        if not line:
            return
        raw = base64.b64decode(line.strip(), validate=True)
        if not 16000 <= len(raw) <= _MAX_BYTES or len(raw) % 2:
            return
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
        segments, _ = model.transcribe(samples, language="nl", beam_size=1, temperature=0,
                                       max_new_tokens=64, condition_on_previous_text=False,
                                       without_timestamps=True, vad_filter=False)
        text = " ".join("".join(s.text for s in segments).split())
        print(base64.b64encode(text[:241].encode()).decode(), flush=True)
        del text, samples, raw, line, segments, _


def _free_gpu() -> bool:
    wsl = "/usr/lib/wsl/lib/nvidia-smi"
    info = subprocess.check_output(
        [wsl if os.access(wsl, os.X_OK) else "nvidia-smi", "-i", "0", "--query-gpu=memory.free,utilization.gpu",
         "--format=csv,noheader,nounits"], timeout=2, stderr=subprocess.DEVNULL, text=True,
    )
    free, busy = map(int, info.strip().split(","))
    return free >= 4096 and busy < 85


def _stop() -> None:
    global _PROCESS, _RETRY
    proc, _PROCESS = _PROCESS, None
    _RETRY = time.monotonic() + 30
    if proc:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2)
        finally:
            _close_pipes(proc)


def _close_pipes(proc: subprocess.Popen) -> None:
    for stream in (proc.stdin, proc.stdout):
        if stream:
            stream.close()


def _start(model_path: str) -> None:
    global _PROCESS, _RETRY
    if not _GATE.acquire(blocking=False):
        return
    try:
        if _PROCESS and _PROCESS.poll() is None or time.monotonic() < _RETRY:
            return
        if not _free_gpu():
            _RETRY = time.monotonic() + 20
            return
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES")
               if k in os.environ}
        env.update(HF_HUB_OFFLINE="1", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="2")
        proc = _PROCESS = subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, model_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
        if (not proc.stdout or not select.select([proc.stdout], [], [], 15)[0]
                or proc.stdout.readline(16).strip() != b"ready"):
            _stop()
            return
    except (OSError, ValueError, subprocess.SubprocessError):
        _stop()
        return
    finally:
        _GATE.release()
    # This background starter can reap its own idle process. Never hold the
    # inference lock while waiting or retire a newer worker after a reconnect.
    proc.wait()
    with _GATE:
        if _PROCESS is proc:
            _PROCESS = None
        _close_pipes(proc)


def warm() -> bool:
    path = os.environ.get("EVA_LOCAL_VOICE_PREVIEW", "")
    if not path or sys.platform != "linux" or not (Path(path) / "model.bin").is_file():
        return False
    if util.find_spec("faster_whisper") is None:
        return False
    try:
        threading.Thread(target=_start, args=(path,), daemon=True, name="eva-preview").start()
    except RuntimeError:
        return False
    return True


def recognize(encoded: str) -> str | None:
    """Never queue, never block the authoritative turn. One outstanding request."""
    from eva.adapters.local_tokenizer import native_text

    if not 21000 <= len(encoded) <= 171000 or not native_text().preview_audio_valid(encoded):
        return None
    if not _PROCESS or _PROCESS.poll() is not None:
        warm()  # A previous hint may have expired during a long conversation.
        return None
    if not _GATE.acquire(blocking=False):
        return None
    try:
        proc = _PROCESS
        if not proc or proc.poll() is not None or not proc.stdin or not proc.stdout:
            return None
        until = time.monotonic() + .85
        os.set_blocking(proc.stdin.fileno(), False)
        remaining = memoryview(encoded.encode("ascii") + b"\n")
        while remaining:
            if not select.select([], [proc.stdin], [], max(0, until - time.monotonic()))[1]:
                _stop()
                return None
            remaining = remaining[os.write(proc.stdin.fileno(), remaining):]
        if not select.select([proc.stdout], [], [], max(0, until - time.monotonic()))[0]:
            _stop()
            return None
        return base64.b64decode(proc.stdout.readline(2048).strip(), validate=True).decode()
    except (OSError, subprocess.SubprocessError):
        _stop()
        return None
    except ValueError:
        return None
    finally:
        _GATE.release()


if __name__ == "__main__":
    _serve(sys.argv[1])
