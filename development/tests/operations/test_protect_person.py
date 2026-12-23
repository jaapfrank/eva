"""Event camera tests. No real controllers, messages, credentials, or profile changes."""
from types import SimpleNamespace
from typing import Any
import subprocess
import threading

import pytest

from eva.operations import protect_person as camera
from eva.operations.doorbell_reflex import DoorbellReflexController


def jpeg(n):
    return b"\xff\xd8\xff" + bytes([n])*600 + b"\xff\xd9"


def test_full_event_uses_one_pinned_stream_with_no_audio_or_files(monkeypatch, tmp_path):
    called = []

    def source(*, camera_hint, camera_entity_id, runtime_root, stream_reader):
        assert (camera_hint, camera_entity_id, runtime_root) == ("Tuin", "camera.tuin", tmp_path)
        return stream_reader("rtsps://example.invalid/synthetic"), "image/jpeg", "Tuin"

    def run(cmd, **kwargs):
        called.append(cmd)
        assert kwargs["stdout"] is subprocess.PIPE and kwargs["stderr"] is subprocess.DEVNULL
        assert cmd[-1] == "pipe:1" and "-an" in cmd and "-sn" in cmd
        assert 0 < kwargs["timeout"] <= 5 and not kwargs.get("shell")
        return SimpleNamespace(returncode=0, stdout=b"".join(jpeg(i) for i in range(6)))

    monkeypatch.setattr(camera, "capture_protect_highres_frame", source)
    monkeypatch.setattr(camera.shutil, "which", lambda binary: "/fake/ffmpeg")
    monkeypatch.setattr(camera.subprocess, "run", run)
    frames = camera.event_series("camera.tuin", "Tuin", tmp_path)
    assert len(called) == 1 and len(frames) == 6 and not list(tmp_path.iterdir())
    for i, (raw, snap, name) in enumerate(frames):
        assert raw == snap.data == jpeg(i)
        assert snap.entity_id == "camera.tuin" and name == "Tuin"


def test_truncated_and_duplicate_frames_are_not_evidence(monkeypatch):
    assert camera._jpegs(jpeg(1) * 2 + jpeg(2) + jpeg(3)[:-2]) == [jpeg(1), jpeg(2)]
    assert camera._jpegs(b"invalid" + jpeg(1)) == []
    monkeypatch.setattr(camera.shutil, "which", lambda binary: "/fake/ffmpeg")

    def late(*args, **kwargs):
        raise subprocess.TimeoutExpired("test", 4, output=jpeg(1)+jpeg(2)[:-1])
    monkeypatch.setattr(camera.subprocess, "run", late)
    assert camera._sample("fixture", camera.time.monotonic() + 4) == [jpeg(1)]


@pytest.mark.parametrize("count", [0, 1, 6])
def test_one_batch_or_original_fallback(monkeypatch, count):
    calls = []
    observed = []
    batch = [(jpeg(i), object(), "Test") for i in range(count)]
    monkeypatch.setattr(camera, "event_series", lambda *_: batch)
    ctrl = SimpleNamespace(_capture_highres=None, _analyze_faces=lambda raw: (observed.append(raw) or [], []),
                           runtime_root=None)
    monkeypatch.setattr(camera.time, "sleep", lambda delay: None)
    def fallback():
        calls.append(True)
        return jpeg(31), object(), "Test"
    frame, name = camera.select_person(ctrl, fallback, camera.PERSON_OFFSETS, None, "camera.test", "Test")
    assert name is None and (frame is None or frame.label == "Test")
    assert observed == ([jpeg(i) for i in range(count)] or [jpeg(31)])
    assert len(calls) == (0 if count else 3)


def test_no_event_stream_on_stop_or_single_shot(monkeypatch):
    monkeypatch.setattr(camera, "event_series", lambda *_: pytest.fail("unexpected camera"))
    ctrl = SimpleNamespace(_capture_highres=None, _analyze_faces=lambda raw: ([], []), runtime_root=None)
    stop = threading.Event()
    stop.set()
    assert camera.select_person(ctrl, lambda: pytest.fail("stopped"), camera.PERSON_OFFSETS,
                                stop, "camera.test", "Test") == (None, None)
    frame, _ = camera.select_person(ctrl, lambda: (jpeg(1), object(), "Test"), (), None, "", "Test")
    assert frame is not None and frame.data == jpeg(1)


def test_resolution_or_camera_suffix_alone_cannot_choose_a_different_camera():
    ctrl = object.__new__(DoorbellReflexController)
    states: list[dict[str, Any]] = [{"entity_id": "camera.zolder_high_resolution_channel_2", "state":"idle"}]
    assert not ctrl._resolve_camera_for_sensor("binary_sensor.garage_person_2", "Garage", states)[0]
    for name in ("tuin_a", "tuin_b"):
        states.append({"entity_id":"camera."+name, "state":"idle", "attributes":{"friendly_name":"Tuin"}})
    assert not ctrl._resolve_camera_for_sensor("binary_sensor.tuin_person", "Tuin", states)[0]
