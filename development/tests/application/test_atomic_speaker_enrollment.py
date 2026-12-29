"""An utterance is one atomic update, even with multiple embedding models."""

from __future__ import annotations

import json
import random
from unittest.mock import Mock, patch

import pytest

from eva.application import biometric_presence as bio
from eva.operations import native_rust_bridge as bridge
from tests import native_biometrics as edge
from eva.operations import sherpa_speaker_bridge as sherpa


@pytest.fixture()
def store(tmp_path, monkeypatch):
    settings = Mock()
    settings.status.return_value = {
        "members": [
            {
                "member_id": "first",
                "display_name": "First",
                "role": "gezin",
                "status": "active",
            }
        ]
    }
    monkeypatch.setattr(bio, "_speaker_sample", lambda pcm, _: (pcm, None))
    monkeypatch.setattr(
        bio,
        "extract_pcm16_voiceprint",
        lambda _: ((1.0,) + (0.0,) * 63, {"f0_median_hz": 100}),
    )
    monkeypatch.setattr(
        sherpa,
        "extract_sherpa_speaker_embedding",
        lambda *a, **k: ((1.0,) + (0.0,) * 511, "sherpa512"),
    )
    monkeypatch.setattr(
        bio, "extract_ecapa192_onnx_if_available", lambda _: (1.0,) + (0.0,) * 191
    )
    return bio.LocalSpeakerBiometrics(tmp_path, settings)


def enroll(store):
    return store.enroll_pcm(member_id="first", pcm_bytes=bytes(32000))


def test_one_complete_write_and_no_partial_profile_on_model_error(store, monkeypatch):
    with patch.object(store, "_write_unlocked", wraps=store._write_unlocked) as writer:
        result = enroll(store)
        assert writer.call_count == 1
    assert result["space"] == "ecapa192"
    before = store.state_file.read_bytes()
    spaces = json.loads(before)["profiles"]["first"]["spaces"]
    assert set(spaces) == {"dsp64", "sherpa512", "ecapa192"}
    assert store.state_file.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(
        bio, "extract_ecapa192_onnx_if_available", lambda _: (0.0,) * 192
    )
    with pytest.raises(ValueError):
        enroll(store)
    assert store.state_file.read_bytes() == before


@pytest.mark.parametrize(
    "data", [b"{", b"{}", b'{"contract":"EvaLocalVoiceprints/v1","profiles":[]}']
)
def test_unreadable_enrollment_never_resets_the_household(store, data):
    store.state_file.write_bytes(data)
    with pytest.raises(ValueError):
        enroll(store)
    assert store.state_file.read_bytes() == data


def test_short_writes_complete_before_publication_and_failure_keeps_prior_state(
    store, monkeypatch
):
    real = bio.os.write
    monkeypatch.setattr(bio.os, "write", lambda fd, buf: real(fd, buf[:113]))
    enroll(store)
    before = store.state_file.read_bytes()
    assert (
        json.loads(before)["profiles"]["first"]["spaces"]["sherpa512"]["samples"] == 1
    )
    monkeypatch.setattr(bio.os, "write", lambda *_: 0)
    with pytest.raises(OSError):
        enroll(store)
    assert store.state_file.read_bytes() == before
    assert not list(store.directory.glob("*.tmp.*"))


def test_revocation_at_lock_acquisition_prevents_commit(store):
    active = store.household_settings.status.return_value
    store.household_settings.status.side_effect = [active, {"members": []}]
    with pytest.raises(PermissionError):
        enroll(store)
    assert not store.state_file.exists()


@pytest.mark.parametrize("dim", [64, 192, 256, 512])
def test_native_enrollment_matches_reference_through_replacement_and_eviction(
    store, dim
):
    if not hasattr(edge.get_native_rust_lib(), "eva_enroll_vectors_v1"):
        pytest.skip("Build eva-native-rs for enrollment tests")
    rng = random.Random(555)
    timestamp = bio._utc_now(None)
    vectors = [[rng.uniform(-1, 1) for _ in range(dim)] for _ in range(12)]
    history = vectors[:2] + vectors + vectors[-3:] * 7

    def apply():
        for vec in history:
            result = store.enroll_embedding(
                member_id="first", embedding=vec, now=timestamp
            )
        assert result["samples"] == 32
        raw = store.state_file.read_bytes()
        space = json.loads(raw)["profiles"]["first"]["spaces"][result["space"]]
        assert len(space["exemplars"]) == 10
        return raw

    with patch.object(bio._biometrics(), "enroll_vectors", edge.native_enroll_vectors):
        expected = apply()
    store.state_file.unlink()
    with patch.object(bridge, "get_native_rust_lib", return_value=None):
        assert apply() == expected


def test_membership_revoked_during_calculation_cannot_publish(store, monkeypatch):
    enroll(store)
    before = store.state_file.read_bytes()

    update = bio._biometrics().enroll_vectors

    def revoked(*args):
        store.household_settings.status.return_value = {"members": []}
        return update(*args)

    monkeypatch.setattr(bio._biometrics(), "enroll_vectors", revoked)
    with pytest.raises(PermissionError):
        enroll(store)
    assert store.state_file.read_bytes() == before


def test_real_household_lock_held_for_publication(store, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    settings = bio.HouseholdHeadSettings(store.directory, owner_telegram_id=101)
    store.household_settings = settings
    owner = settings.status()["members"][0]["member_id"]
    original = store._write_unlocked

    def publish(state):
        with settings.lock_file.open("r+") as check:
            with pytest.raises(BlockingIOError):
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original(state)

    monkeypatch.setattr(store, "_write_unlocked", publish)
    store.enroll_pcm(member_id=owner, pcm_bytes=bytes(32000))
    assert store.state_file.exists()


def test_a_single_spectral_example_cannot_supply_missing_centroid_support(
    store, monkeypatch
):
    enroll(store)
    state = store._read_unlocked()
    dsp = state["profiles"]["first"]["spaces"]["dsp64"]
    dsp["vector"] = [0.8, 0.6] + [0.0] * 62
    store._write_unlocked(state)
    monkeypatch.setattr(
        bio,
        "extract_pcm16_voiceprint",
        lambda _: (
            (1.0,) + (0.0,) * 63,
            dict(
                f0_median_hz=119, voiced_frames=50, pitched_frames=40, voicing_ratio=0.8
            ),
        ),
    )
    actual = store.match_pcm(bytes(32000))
    with patch.object(bridge, "get_native_rust_lib", return_value=None):
        assert actual == store.match_pcm(bytes(32000))
    assert actual["status"] == "unknown_voice" and "member_id" not in actual


@pytest.mark.parametrize("support,accepted", [(2, False), (3, True)])
def test_marginal_live_candidate_requires_a_majority_of_enrolled_examples(
    store, monkeypatch, support, accepted
):
    enroll(store)
    state = store._read_unlocked()
    row = state["profiles"]["first"]["spaces"]["sherpa512"]
    row["vector"] = [0.6, 0.8] + [0.0] * 510
    row["exemplars"] = [row["vector"]] * support + [[0.0, 1.0] + [0.0] * 510] * (
        4 - support
    )
    store._write_unlocked(state)
    monkeypatch.setattr(
        bio,
        "extract_pcm16_voiceprint",
        lambda _: (
            (1.0,) + (0.0,) * 63,
            dict(
                f0_median_hz=100, voiced_frames=50, pitched_frames=40, voicing_ratio=0.8
            ),
        ),
    )
    actual = store.match_pcm(bytes(32000))
    with patch.object(bridge, "get_native_rust_lib", return_value=None):
        assert actual == store.match_pcm(bytes(32000))
    assert ("member_id" in actual) is accepted


def test_one_example_cannot_cancel_a_stronger_competing_centroid(store, monkeypatch):
    enroll(store)
    state = store._read_unlocked()
    dsp = state["profiles"]["first"]["spaces"]["dsp64"]
    dsp["vector"] = [0.75, (1 - 0.75**2) ** 0.5] + [0.0] * 62
    store.household_settings.status.return_value["members"].append(
        dict(member_id="second", display_name="Second", status="active", role="gezin")
    )
    state["profiles"]["second"] = {
        "spaces": {
            "dsp64": {
                "vector": [0.95, (1 - 0.95**2) ** 0.5] + [0.0] * 62,
                "f0_median_hz": 100.0,
            }
        }
    }
    store._write_unlocked(state)
    monkeypatch.setattr(
        bio,
        "extract_pcm16_voiceprint",
        lambda _: (
            (1.0,) + (0.0,) * 63,
            dict(
                f0_median_hz=100, voiced_frames=50, pitched_frames=40, voicing_ratio=0.8
            ),
        ),
    )
    actual = store.match_pcm(bytes(32000))
    with patch.object(bridge, "get_native_rust_lib", return_value=None):
        assert actual == store.match_pcm(bytes(32000))
    assert actual["reason"] == "ambiguous_household" and "member_id" not in actual


@pytest.mark.parametrize("dim,space", [(64, "dsp64"), (192, "ecapa192"), (256, "sherpa256"), (512, "sherpa512")])
def test_direct_speaker_vector_preserves_space_and_normalization(store, dim, space):
    # The persisted centroid is rounded, but the live query must keep full precision.
    values = [1, -3.0, 7] + [0.0] * (dim - 3)
    expected = tuple(v / (59 ** 0.5) for v in values)
    assert bio._biometrics().speaker_embedding(tuple(values)) == (space, expected)
    assert store.enroll_embedding(member_id="first", embedding=values)["space"] == space
    with patch.object(store, "_match_vector", return_value={}) as score:
        now = bio._utc_now(None)
        store.match_embedding(values, now=now)
        score.assert_called_once_with(expected, space=space, now=now)


@pytest.mark.parametrize("bad", [True, "1", None, float("inf"), float("nan"), 1e-9, 1e300, 0])
def test_bad_speaker_input_cannot_replace_reference(store, bad):
    enroll(store)
    before = store.state_file.read_bytes()
    values = [bad] + [0.0] * 63
    with pytest.raises(ValueError):
        store.enroll_embedding(member_id="first", embedding=values)
    with pytest.raises(ValueError):
        store.match_embedding(values)
    assert store.state_file.read_bytes() == before


def test_summary_never_materializes_vectors_and_retains_feature_order(store):
    enroll(store)
    enrollment = enroll(store)
    with patch.object(store, "_decode_snapshot", side_effect=AssertionError("profile data decoded")):
        members = store.status_summary()["members"]
    assert members == [{
        "member_id": "first", "display_name": "First", "role": "gezin",
        "spaces": ["dsp64", "sherpa512", "ecapa192"], "enrolled": True,
        "sample_count": 6, "updated_at": enrollment["updated_at"],
    }]
    store.household_settings.status.return_value = {"members": []}
    assert not store.status_summary()["members"]


@pytest.mark.parametrize("seconds,frames,pitched,ratio,reason", [
    (None, 10, 5, 0.20, None), (0.349, 9, 5, 0.20, "non_speech_ambient_audio"),
    (None, 10, 4, 0.20, "non_speech_ambient_audio"), (None, 10, 5, 0.199, "non_speech_ambient_audio"),
    (0.35, 1, 0, 0, None), (0.35, None, 0, 0, "unvoiced_silero_speech"),
    (None, None, 0, 0, "insufficient_voiced_audio"),
])
def test_native_speech_gate_preserves_whisper_boundaries(seconds, frames, pitched, ratio, reason):
    verdict = bio._biometrics().speaker_signal(True, seconds, frames, pitched, ratio)
    if reason is None:
        assert verdict is None
    else:
        assert verdict["reason"] == reason
        assert verdict["status"] == ("unknown_voice" if reason == "unvoiced_silero_speech" else "no_speech")


@pytest.mark.parametrize("hit,reason", [
    ((-3, 0, 0), "ambiguous_household"), ((-2, 0, 0), "f0_pitch_mismatch"),
    ((2, 1, 1), None), ((0, float("nan"), 1), None), ((0, 1, float("nan")), None),
    ((0, 0.819999, 1), None), ((0, 1, 0.084999), None),
])
def test_native_speaker_verdict_hides_identity_for_inconclusive_results(store, hit, reason):
    allowed = store._active_household_map(bio._utc_now(None))
    verdict = store._native_result(hit, tuple(allowed), allowed, "dsp64")
    assert verdict["status"] == "unknown_voice"
    assert verdict.get("reason") == reason
    assert "member_id" not in verdict and "display_name" not in verdict
