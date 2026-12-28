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


def test_speaker_embedding_trims_quiet_edges_but_not_internal_pauses():
    from eva.operations.sherpa_speaker_bridge import _trim_speaker_edges

    for level in (90, 3000):
        quiet = array("h", [1, -1] * 1600).tobytes()
        words = array("h", [level, -level] * 1600).tobytes()
        phrase = words + quiet + words
        assert _trim_speaker_edges(quiet + phrase + quiet, 16000) == phrase
        assert _trim_speaker_edges(quiet + words + quiet, 16000) == quiet + words + quiet
        assert _trim_speaker_edges(words, 16000) == words
    assert _trim_speaker_edges(bytes(12000), 16000) == bytes(12000)


def test_native_sherpa_buffers_match_python_without_carrying_audio(monkeypatch):
    import random
    import struct

    import pytest

    from eva.operations import native_rust_bridge as bridge
    from eva.operations.sherpa_speaker_bridge import (
        _sherpa_input,
        _trim_speaker_edges,
        normalize_pcm16_loudness,
    )

    lib = bridge.get_native_rust_lib()
    if not hasattr(lib, "eva_sherpa_input_v1"):
        pytest.skip("Build eva-native-rs for the PCM parity test")

    def snapshot(pcm):
        return (
            normalize_pcm16_loudness(pcm),
            normalize_pcm16_loudness(pcm + b"\x7f", target_rms=4800.0, max_gain=5.0),
            _trim_speaker_edges(pcm, 16000),
            *(bytes(_sherpa_input(pcm, detector=detector, margin=margin) or ())
              for detector, margin in ((True, 0), (True, 2560), (False, 0))),
        )

    rng = random.Random(547)
    clips = [struct.pack("<hh", peak, -peak) * 2100
             for peak in (0, 219, 220, 249, 250, 319, 320, 4200, 15999, 16000, 32767)]
    clips += [bytes(640) + rng.randbytes(8546) + bytes(1280),
              struct.pack("<hh", -32768, 32767) * 1600,
              struct.pack("<h", 255) * 31 + bytes(8000)]
    for pcm in clips:
        assert bridge.native_sherpa_input(pcm, detector=True, margin=2560) is not None
        assert bridge.native_sherpa_input(pcm, detector=False, margin=0) is not None
        assert bridge.native_speech_level(pcm, 4200.0, 4.2, 0.35, 29500) is not None
        if len(pcm) >= 8000:
            assert bridge.native_speaker_edges(pcm) is not None
        actual = snapshot(pcm)
        with monkeypatch.context() as fallback:
            fallback.setattr(bridge, "get_native_rust_lib", lambda: None)
            assert actual == snapshot(pcm)


def test_embedding_stream_receives_only_current_samples_and_skips_silence():
    import struct

    from eva.operations.sherpa_speaker_bridge import SherpaSpeakerExtractor

    api = Mock()
    api.SherpaOnnxSpeakerEmbeddingExtractorComputeEmbedding.return_value = (ctypes.c_float * 192)(3, 4)
    extractor = object.__new__(SherpaSpeakerExtractor)
    extractor._lock = threading.Lock()
    extractor._api = api
    extractor._extractor = ctypes.c_void_p(1)
    extractor.dim = 192
    for level in (3000, 0, -4000):
        pcm = struct.pack("<h", level) * 3200 + b"\x7f"
        vec = extractor.extract_pcm16(pcm)
        if level == 0:
            assert vec is None
            continue
        assert vec is not None and vec[:2] == (0.6, 0.8)
        _, rate, samples, count = api.SherpaOnnxOnlineStreamAcceptWaveform.call_args.args
        assert (rate, count) == (16000, 3200)
        assert list(samples) == [level * 5 / 32768] * count
    assert api.SherpaOnnxOnlineStreamAcceptWaveform.call_count == 2
    assert api.SherpaOnnxDestroyOnlineStream.call_count == 2
    assert api.SherpaOnnxSpeakerEmbeddingExtractorDestroyEmbedding.call_count == 2
