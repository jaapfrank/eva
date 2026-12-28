from unittest.mock import Mock

import pytest

from eva.application import biometric_presence as bio
from eva.operations import native_rust_bridge, sherpa_speaker_bridge


def _axis(size, axis):
    return tuple(float(i == axis) for i in range(size))


def _store(tmp_path):
    members = [dict(member_id=k, role="gezin", display_name=k, status="active") for k in ("one", "two")]
    settings = Mock()
    settings.status.return_value = {"members": members}
    return bio.LocalSpeakerBiometrics(tmp_path, settings)


def test_enrollment_and_match_use_only_the_same_confirmed_speech(tmp_path, monkeypatch):
    store = _store(tmp_path)
    sample = b"\x00\x10" * 16000
    speech = sample[3200:-3200]
    adjusted = b"\x00\x20" * (len(speech) // 2)
    calls = []

    def detect(pcm, **kwargs):
        assert pcm == sample
        return speech

    def normalize(pcm, **kwargs):
        assert pcm == speech
        assert kwargs == {"target_rms": 4200.0, "max_gain": 5.0}
        return adjusted

    def embed(pcm, **kwargs):
        calls.append(pcm)
        return _axis(512, 0), "sherpa512"

    monkeypatch.setattr(sherpa_speaker_bridge, "extract_sherpa_vad_speech_pcm", detect)
    monkeypatch.setattr(sherpa_speaker_bridge, "normalize_pcm16_loudness", normalize)
    monkeypatch.setattr(sherpa_speaker_bridge, "extract_sherpa_speaker_embedding", embed)
    monkeypatch.setattr(bio, "extract_ecapa192_onnx_if_available", lambda pcm: None)
    monkeypatch.setattr(bio, "extract_pcm16_voiceprint", lambda pcm: (
        _axis(64, 0), dict(f0_median_hz=125, voiced_frames=50, pitched_frames=50, voicing_ratio=1.0)))
    store.enroll_pcm(member_id="one", pcm_bytes=sample)
    assert store.match_pcm(sample)["member_id"] == "one"
    assert calls == [adjusted, adjusted]
    before = store.state_file.read_bytes()
    monkeypatch.setattr(sherpa_speaker_bridge, "extract_sherpa_vad_speech_pcm", lambda *a, **k: b"")
    assert store.match_pcm(sample)["status"] == "no_speech"
    with pytest.raises(ValueError):
        store.enroll_pcm(member_id="one", pcm_bytes=sample)
    assert before == store.state_file.read_bytes()


@pytest.mark.parametrize("without_edge_library", [False, True])
def test_existing_neural_candidate_cannot_be_replaced_by_a_different_dsp_speaker(tmp_path, monkeypatch, without_edge_library):
    if without_edge_library:
        monkeypatch.setattr(native_rust_bridge, "get_native_rust_lib", lambda: None)
    store = _store(tmp_path)
    for axis, name in enumerate(("one", "two")):
        for dim in [64, 512]:
            store.enroll_embedding(member_id=name, embedding=_axis(dim, axis))
    before = store.state_file.read_bytes()

    def score(axis):
        return store._match_vector(_axis(512, 0), space="sherpa512", now=bio._utc_now(None),
                                   observed_f0_hz=120.0, require_f0=True, dsp_vector=_axis(64, axis))

    assert score(0)["member_id"] == "one"
    denied = score(1)
    assert denied["status"] == "unknown_voice" and denied["reason"] == "ambiguous_household"
    assert "member_id" not in denied and "display_name" not in denied
    assert score(2)["member_id"] == "one"  # No qualifying DSP competitor.
    assert store.match_embedding(_axis(512, 2))["status"] == "unknown_voice"
    assert store.state_file.read_bytes() == before


def test_revocation_during_speech_processing_prevents_enrollment(tmp_path, monkeypatch):
    store = _store(tmp_path)
    pcm = b"\0\x10" * 16000
    monkeypatch.setattr(sherpa_speaker_bridge, "extract_sherpa_vad_speech_pcm", lambda *a, **k: None)
    monkeypatch.setattr(bio, "extract_pcm16_voiceprint", lambda pcm: (_axis(64, 0), {}))
    monkeypatch.setattr(bio, "extract_ecapa192_onnx_if_available", lambda pcm: None)

    def revoke(*args, **kwargs):
        monkeypatch.setattr(store.household_settings, "status", lambda **kw: {"members": []})
        return _axis(512, 0), "sherpa512"

    monkeypatch.setattr(sherpa_speaker_bridge, "extract_sherpa_speaker_embedding", revoke)
    with pytest.raises(PermissionError):
        store.enroll_pcm(member_id="one", pcm_bytes=pcm)
    assert not store.state_file.exists()


@pytest.mark.parametrize("without_edge_library", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_mixed_profiles_still_detect_a_competing_voice(tmp_path, monkeypatch, without_edge_library, missing):
    if without_edge_library:
        monkeypatch.setattr(native_rust_bridge, "get_native_rust_lib", lambda: None)
    store = _store(tmp_path)
    store._upsert_vector(member_id="one", display_name="one", space="sherpa512", vector=_axis(512, 0),
                         meta={"f0_median_hz": 120.0}, now=bio._utc_now(None))
    store.enroll_embedding(member_id="two", embedding=_axis(64, 1))
    if not missing:
        store._upsert_vector(member_id="one", display_name="one", space="dsp64", vector=_axis(64, 0),
                             meta={"f0_median_hz": 230.0}, now=bio._utc_now(None))
    verdict = store._match_vector(_axis(512, 0), space="sherpa512", now=bio._utc_now(None),
                                  observed_f0_hz=120.0, require_f0=True, dsp_vector=_axis(64, 1))
    assert verdict["status"] == "unknown_voice" and verdict["reason"] == "ambiguous_household"
    assert "member_id" not in verdict
