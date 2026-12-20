"""Simulate a detector that needs silence before and after the utterance."""
import ctypes
import threading
from array import array
from types import SimpleNamespace
from unittest.mock import Mock

from eva.operations.sherpa_speaker_bridge import SherpaSileroVadGate


def test_context_for_detection_cannot_add_silence_to_biometric_sample():
    pcm = array("h", [3000, -3000] * 2200).tobytes()
    api = Mock()
    api.SherpaOnnxVoiceActivityDetectorEmpty.side_effect = [True, False, True]
    api.SherpaOnnxVoiceActivityDetectorFront.return_value = SimpleNamespace(
        contents=SimpleNamespace(start=0, n=9520))
    gate = object.__new__(SherpaSileroVadGate)
    gate._lock = threading.Lock()
    gate._api = api
    gate._vad = ctypes.c_void_p(1)
    try:
        assert gate.extract_speech_pcm16(pcm) == pcm
        assert api.SherpaOnnxVoiceActivityDetectorFlush.call_count == 2
    finally:
        gate.close()


def test_old_voice_is_never_used_for_new_short_clip(monkeypatch):
    attempted = []
    def detect(self, pcm, *, sample_rate, margin):
        attempted.append((pcm, margin))
        return pcm if margin or pcm == first else b""
    monkeypatch.setattr(SherpaSileroVadGate, "_detect", detect)
    gate = object.__new__(SherpaSileroVadGate)
    first, second = b"a" * 10000, b"b" * 8400
    assert gate.extract_speech_pcm16(first) == first
    assert gate.extract_speech_pcm16(second) == second
    assert attempted == [(first, 0), (second, 0), (second, 2560)]
