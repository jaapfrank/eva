"""Exercise the actual Rust ABI with a scripted detector and synthetic audio only."""
from __future__ import annotations

import ctypes as c
import random
import threading
from unittest.mock import Mock, patch

import pytest

from eva.operations import native_rust_bridge as bridge
from eva.operations import sherpa_speaker_bridge as sherpa


class Detector:
    """Expose the same scripted queue to the Python reference and the C ABI."""

    def __init__(self, passes):
        self.passes = iter(passes)
        self.queue = []
        self.pending = None
        self.frames = []
        self.chunk_sizes = []
        self.current = []
        self.destroyed = self.popped = self.resets = 0

    def SherpaOnnxVoiceActivityDetectorReset(self, vad):
        self.resets += 1
        self.current = []

    def SherpaOnnxVoiceActivityDetectorAcceptWaveform(self, vad, data, n):
        self.current.append(c.string_at(data, n * c.sizeof(c.c_float)))
        self.chunk_sizes.append(n)

    def SherpaOnnxVoiceActivityDetectorFlush(self, vad):
        self.frames.append(b"".join(self.current))
        self.queue = list(next(self.passes))

    def SherpaOnnxVoiceActivityDetectorEmpty(self, vad):
        return int(not self.queue)

    def SherpaOnnxVoiceActivityDetectorFront(self, vad):
        if self.queue[0] is None:
            return None
        start, size = self.queue[0]
        self.pending = sherpa._SherpaSpeechSegment(start, None, size)
        return c.pointer(self.pending)

    def SherpaOnnxDestroySpeechSegment(self, ptr):
        self.destroyed += 1
        self.pending = None

    def SherpaOnnxVoiceActivityDetectorPop(self, vad):
        self.popped += 1
        self.queue.pop(0)

    def SherpaOnnxDestroyVoiceActivityDetector(self, vad):
        pass

    def bind(self):
        def front(vad):
            segment = self.SherpaOnnxVoiceActivityDetectorFront(vad)
            return c.cast(segment, c.c_void_p).value if segment else None

        action = c.CFUNCTYPE(None, c.c_void_p)
        self.callbacks = [
            action(self.SherpaOnnxVoiceActivityDetectorReset),
            c.CFUNCTYPE(None, c.c_void_p, c.POINTER(c.c_float), c.c_int32)(
                self.SherpaOnnxVoiceActivityDetectorAcceptWaveform),
            action(self.SherpaOnnxVoiceActivityDetectorFlush),
            c.CFUNCTYPE(c.c_int32, c.c_void_p)(self.SherpaOnnxVoiceActivityDetectorEmpty),
            c.CFUNCTYPE(c.c_void_p, c.c_void_p)(front),
            action(self.SherpaOnnxDestroySpeechSegment),
            action(self.SherpaOnnxVoiceActivityDetectorPop),
        ]
        table = bridge.SileroFunctions(*(c.cast(fn, c.c_void_p) for fn in self.callbacks))
        setattr(table, "owner", self)
        return table


def _gate(api, native):
    gate = object.__new__(sherpa.SherpaSileroVadGate)
    gate._lock = threading.Lock()
    gate._api = api
    gate._vad = c.c_void_p(1)
    gate._native_vad = api.bind() if native else None
    return gate


@pytest.fixture()
def native_lib():
    lib = bridge.get_native_rust_lib()
    if not hasattr(lib, "eva_silero_vad_v1"):
        pytest.skip("Build eva-native-rs for Silero ABI tests")
    return lib


@pytest.mark.parametrize("size,passes", [
    (6400, [[(0, 3200)]]),
    (7999, [[(-100, 1000), (3150, 2000)]]),
    (8000, [[(0, 4000)]]),
    (8001, [[(0, 3999)], [(0, 9120)]]),
    (9600, [[(2200, 3000), (0, 2300), (333, 2), None, (-1, -3)]]),
    (9800, [[], [(0, 2560), (7460, 2560)]]),
    (10000, [[(300, 1000)], [(2560, 1000)]]),  # A tie must keep the original slice.
    (10900, [[(100, 2500)], [(2560, 2), (6999, 5000)]]),
    (13000, [[(200, 300)], [(0, 3000), (6000, 7000), (4000, 600)]]),
    (322000, [[(-2147483648, 2147483647), (0, 2147483647)]]),
])
def test_frames_original_bytes_and_cleanup_match_reference(native_lib, size, passes):
    pcm = random.Random(554).randbytes(size)
    left, right = Detector(passes), Detector(passes)
    a, b = _gate(left, False), _gate(right, True)
    try:
        with patch.object(bridge, "get_native_rust_lib", return_value=None):
            reference = a.extract_speech_pcm16(pcm)
        with patch.object(b, "_detect", side_effect=AssertionError("unexpected Python fallback")):
            assert b.extract_speech_pcm16(pcm) == reference
        assert left.frames == right.frames and len(right.frames) == len(passes)
        assert left.chunk_sizes == right.chunk_sizes and max(right.chunk_sizes) == 512
        assert left.resets == right.resets == 2 * len(passes)
        assert left.destroyed == right.destroyed == sum(x is not None for row in passes for x in row)
        assert left.popped == right.popped == sum(map(len, passes))
        assert not right.queue and right.pending is None
    finally:
        a.close()
        b.close()


def test_short_silent_closed_and_wrong_rate_never_query_detector(native_lib):
    api = Detector([])
    gate = _gate(api, True)
    pcm = b"\x00\x40" * 4800
    try:
        assert gate.extract_speech_pcm16(pcm[:6399]) == b""
        assert gate.extract_speech_pcm16(pcm, sample_rate=8000) == b""
        assert gate.extract_speech_pcm16(bytes(9600)) == b""
    finally:
        gate.close()
    assert gate.extract_speech_pcm16(pcm) == b""
    assert not api.frames and api.resets == 0


def test_stuck_queue_is_bounded_and_never_publishes_partial_speech(native_lib):
    api = Detector([[(0, 4550)] * 1025])
    gate = _gate(api, True)
    try:
        with patch.object(gate, "_detect", side_effect=AssertionError("unsafe fallback")):
            assert gate.extract_speech_pcm16(b"\x00\x20" * 5100) == b""
        assert api.resets == 2 and api.popped == api.destroyed == 1024
        # A broken reset left a span in the queue. It cannot reach the next clip.
        assert gate.extract_speech_pcm16(b"\x00\x30" * 5100) == b""
        assert api.resets == 4 and len(api.frames) == 1
    finally:
        gate.close()


def test_legacy_library_and_mocked_api_use_reference_path(monkeypatch):
    assert bridge.bind_silero(Mock(spec=c.CDLL)) is None
    pcm = b"\x00\x40" * 4800
    api = Detector([[(100, 4300)]])
    gate = _gate(api, True)
    monkeypatch.setattr(bridge, "get_native_rust_lib", lambda: object())
    try:
        assert gate.extract_speech_pcm16(pcm) == pcm[200:8800]
    finally:
        gate.close()
