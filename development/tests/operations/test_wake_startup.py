"""Offline local wake/STT startup and shutdown. No microphone or model."""
from concurrent.futures import ThreadPoolExecutor
import base64
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from eva.operations.appliance_fastpath import LocalDutchWakeWordDaemon, SpeechClip


def _wait(predicate):
    until = time.perf_counter() + 4
    while not predicate() and time.perf_counter() < until:
        time.sleep(0.005)
    assert predicate()


def _clip(peak=0):
    # Already decoded PCM, so this test never has to load the audio extension.
    clip = SpeechClip.__new__(SpeechClip)
    clip.started = time.monotonic()
    clip.peak = peak
    clip.pcm = peak.to_bytes(2, "little") * 3200
    clip.encoded = base64.b64encode(clip.pcm).decode()
    clip.canonical = True
    return clip


def _assert_gone(proc):
    assert proc.poll() is not None
    assert proc.stdin.closed and proc.stdout.closed


@pytest.mark.parametrize("phase", ["silent", "ready"])
def test_two_closers_cancel_only_unpublished_worker(tmp_path, phase):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    daemon.START_TIMEOUT_SECONDS = 8
    entered, release = threading.Event(), threading.Event()
    processes = []
    original = daemon._worker_reply

    def reply(proc, payload=None):
        processes.append(proc)
        if phase == "silent":
            entered.set()
        return original(proc, payload)

    def start(*, prepare: bool = False):
        assert prepare
        script = "import sys; sys.stdin.readline()"
        if phase == "ready":
            script = """print('{"ready":true}', flush=True); """ + script
        result = daemon._start_worker([sys.executable, "-ISB", "-c", script], "test")
        if phase == "ready":
            assert result[0] is not None
            entered.set()
            assert release.wait(5)
        return result

    daemon._worker_reply = reply
    daemon._spawn_python_worker_locked = start
    try:
        with patch.object(daemon, "_ensure_reaper_locked") as reaper, ThreadPoolExecutor(2) as pool:
            daemon.prepare_transcription()
            assert entered.wait(4)
            assert daemon.transcribe_clip(_clip())["transcript"] == ""
            assert not daemon.check_pcm16_b64(_clip())["detected"]
            closing = [pool.submit(daemon.close) for _ in range(2)]
            _wait(lambda: daemon._closed)
            release.set()
            for future in closing:
                future.result(timeout=3)
            for _ in range(10):
                daemon.prepare_transcription()
            assert len(processes) == 1
            _assert_gone(processes[0])
            assert daemon._stt_proc is daemon._proc is None
            assert not daemon._preparing and not daemon._reaper_running
            reaper.assert_not_called()
    finally:
        release.set()
        daemon.close()


def test_failed_hints_back_off_but_real_quiet_audio_can_start_immediately(tmp_path):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    daemon.PREPARE_RETRY_SECONDS = 60
    starts = []

    def start(*, prepare: bool = False):
        starts.append(prepare)
        if prepare:
            return None, ""
        script = """import sys
print('{"ready":true}', flush=True)
for line in sys.stdin:
    print('{"full_text":"ok"}',flush=True)
"""
        return daemon._start_worker([sys.executable, "-ISB", "-c", script], "test")

    daemon._spawn_python_worker_locked = start
    try:
        for _ in range(6):
            daemon.prepare_transcription()
            _wait(lambda: not daemon._preparing)
        assert starts == [True]
        assert daemon.transcribe_clip(_clip(1))["transcript"] == "ok"
        proc = daemon._stt_proc
        last = daemon._stt_last_used_mono
        for _ in range(100):
            daemon.prepare_transcription()
        assert daemon._prepare_after == 0 and daemon._stt_last_used_mono == last
        assert starts == [True, False]
    finally:
        daemon.close()
    _wait(lambda: not daemon._reaper_running)
    _assert_gone(proc)


def test_close_preserves_inflight_recognition(tmp_path):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def read():
        entered.set()
        assert release.wait(4)
        return '{"full_text":"done"}'

    proc = SimpleNamespace(stdin=Mock(), stdout=Mock(readline=read))
    with patch.object(daemon, "_ensure_stt_worker_locked", return_value=proc), ThreadPoolExecutor(2) as pool:
        try:
            actual = pool.submit(daemon.transcribe_clip, _clip(40))
            assert entered.wait(3)
            closing = pool.submit(daemon.close)
            _wait(lambda: daemon._closed)
            assert not closing.done()
            release.set()
            assert actual.result(timeout=3)["transcript"] == "done"
            closing.result(timeout=3)
        finally:
            release.set()
            daemon.close()


def test_dead_ready_process_is_not_advertised_and_next_hint_replaces_it(tmp_path):
    daemon = LocalDutchWakeWordDaemon(tmp_path)
    stale, name = daemon._start_worker(
        [sys.executable, "-ISB", "-c", """print('{"ready":true}', flush=True)"""], "old")
    assert stale is not None
    try:
        stale.wait(timeout=4)
        daemon._stt_proc, daemon._stt_engine = stale, name
        assert daemon.status()["transcriber"] == ""

        def start(*, prepare: bool = False):
            assert prepare
            script = """print('{"ready":true}', flush=True); input()"""
            return daemon._start_worker([sys.executable, "-ISB", "-c", script], "new")

        daemon._spawn_python_worker_locked = start
        daemon.prepare_transcription()
        _wait(lambda: not daemon._preparing)
        assert daemon.status()["transcriber"] == "new"
        current = daemon._stt_proc
        _assert_gone(stale)
    finally:
        daemon.close()
        assert stale.stdout is not None
        if not stale.stdout.closed:
            daemon._terminate_proc(stale)
    _wait(lambda: not daemon._reaper_running)
    _assert_gone(current)
