"""Live PCM needs support from the same paired reference on the same turn."""

import math
from unittest.mock import Mock, patch

import pytest

from eva.application import biometric_presence as bio
from eva.operations import native_rust_bridge as bridge
from eva.operations import sherpa_speaker_bridge as sherpa


def vector(length, score):
    return (score, math.sqrt(1 - score * score)) + (0.0,) * (length - 2)


@pytest.mark.parametrize("size", [12000, 64000])
@pytest.mark.parametrize(
    "pitch,neural,spectrum,expected",
    [
        (119.0, 0.72, 0.75, False),
        (109.0, 0.72, 0.54, False),
        (100.0, 0.62, 0.75, False),
        (100.0, 0.66, 0.75, True),
        (119.0, 0.72, 0.86, True),
        (100.0, 0.54, 0.98, False),
    ],
)
def test_same_speaker_must_be_supported(
    tmp_path, monkeypatch, pitch, neural, spectrum, expected, size
):
    settings = Mock()
    settings.status.return_value = {
        "members": [
            dict(
                member_id="owner-test",
                display_name="Test",
                role="gezinshoofd",
                status="active",
            ),
        ]
    }
    store = bio.LocalSpeakerBiometrics(tmp_path, settings)
    for name, length in (("sherpa512", 512), ("dsp64", 64)):
        store._upsert_vector(
            member_id="owner-test",
            display_name="Test",
            space=name,
            vector=vector(length, 1.0),
            meta={"f0_median_hz": 100.0},
            now=bio._utc_now(None),
        )
    before = store.state_file.read_bytes()
    monkeypatch.setattr(sherpa, "extract_sherpa_vad_speech_pcm", lambda *a, **k: None)
    monkeypatch.setattr(
        sherpa,
        "extract_sherpa_speaker_embedding",
        lambda *a, **k: (vector(512, neural), "sherpa512"),
    )
    monkeypatch.setattr(
        bio,
        "extract_pcm16_voiceprint",
        lambda _: (
            vector(64, spectrum),
            dict(
                f0_median_hz=pitch,
                voiced_frames=40,
                pitched_frames=30,
                voicing_ratio=0.75,
            ),
        ),
    )
    with patch.object(bridge, "get_native_rust_lib", return_value=None):
        reference = store.match_pcm(bytes(size))
    if hasattr(bridge.get_native_rust_lib(), "eva_silero_vad_v1"):
        with patch.object(
            store, "_decode_snapshot", side_effect=AssertionError("unexpected fallback")
        ):
            assert store.match_pcm(bytes(size)) == reference
    if expected:
        assert reference["member_id"] == "owner-test"
    else:
        assert reference["status"] == "unknown_voice"
        assert "member_id" not in reference and "display_name" not in reference
    assert store.state_file.read_bytes() == before


@pytest.mark.parametrize("damaged", [False, True])
def test_missing_pitch_or_damaged_reference_cannot_remove_the_paired_check(
    tmp_path, monkeypatch, damaged
):
    settings = Mock()
    settings.status.return_value = {
        "members": [
            dict(member_id=name, display_name=name, role="gezin", status="active")
            for name in ("first", "second")
        ]
    }
    store = bio.LocalSpeakerBiometrics(tmp_path, settings)
    for name in ("first", "second"):
        for space, size in (("sherpa512", 512), ("dsp64", 64)):
            store._upsert_vector(
                member_id=name,
                display_name=name,
                space=space,
                vector=vector(size, 1.0 if name == "first" else 0.0),
                meta={"f0_median_hz": 100.0},
                now=bio._utc_now(None),
            )
    monkeypatch.setattr(sherpa, "extract_sherpa_vad_speech_pcm", lambda pcm, **kw: pcm)
    monkeypatch.setattr(sherpa, "normalize_pcm16_loudness", lambda pcm, **kw: pcm)
    monkeypatch.setattr(
        sherpa,
        "extract_sherpa_speaker_embedding",
        lambda *a, **kw: (vector(512, 1.0), "sherpa512"),
    )
    monkeypatch.setattr(
        bio,
        "extract_pcm16_voiceprint",
        lambda _: (
            vector(64, 0.0),
            dict(
                f0_median_hz=100,
                voiced_frames=50,
                pitched_frames=40 if damaged else 2,
                voicing_ratio=0.04,
            ),
        ),
    )
    if damaged:
        snapshot = store._read_unlocked()
        snapshot["profiles"]["first"]["spaces"]["dsp64"]["vector"].pop()
        store._write_unlocked(snapshot)
    actual = store.match_pcm(bytes(16000))
    with patch.object(bridge, "get_native_rust_lib", return_value=None):
        assert actual == store.match_pcm(bytes(16000))
    assert actual["status"] == "unknown_voice" and "member_id" not in actual
    assert store.match_embedding(vector(512, 1.0))["member_id"] == "first"
