"""Synthetic parity checks for local neural speaker matching. No recording or model needed."""

import json
import math
import random
from unittest.mock import Mock, patch

import pytest

from eva.application import biometric_presence as bio
from tests import native_biometrics as bridge
from eva.operations import sherpa_speaker_bridge as sherpa


@pytest.fixture()
def store(tmp_path):
    if not hasattr(bridge.get_native_rust_lib(), "eva_neural_speaker_v1"):
        pytest.skip("Build eva-native-rs for native speaker parity tests")
    settings = Mock()
    settings.status.return_value = {"members": [
        {"member_id": name, "role": "gezin", "status": "active", "display_name": name}
        for name in ("absent", "first", "second")
    ]}
    return bio.LocalSpeakerBiometrics(tmp_path, settings)


def _axis(dim, i=0):
    return tuple(float(n == i) for n in range(dim))


def _reference(score, *, pitch=100.0):
    return {"vector": [score, math.sqrt(1 - score * score)] + [0.0] * 510, "f0_median_hz": pitch}


def _save(store, **profiles):
    state = {"contract": "EvaLocalVoiceprints/v1",
             "profiles": {key: {"spaces": value} for key, value in profiles.items()}}
    store._write_unlocked(state)
    return store.state_file.read_bytes()


def _both(store, vector, space="sherpa512", pitch: float | None = 100.0, required=True, dsp=None):
    before = store.state_file.read_bytes()
    options = dict(space=space, now=bio._utc_now(None), observed_f0_hz=pitch,
                   require_f0=required, dsp_vector=dsp)
    with patch.object(store, "_decode_snapshot", side_effect=AssertionError("unexpected Python fallback")):
        actual = store._match_vector(vector, **options)
    allowed = store._active_household_map(options["now"])
    active = tuple(allowed)
    hit = bridge.native_neural_speaker(before, active, space, vector, pitch, required, dsp)
    assert hit is not None
    expected = store._native_result(hit, active, allowed, space)
    assert actual == expected
    assert store.state_file.read_bytes() == before
    return actual


@pytest.mark.parametrize("space,dim", [("ecapa192", 192), ("sherpa192", 192), ("sherpa256", 256), ("sherpa512", 512)])
def test_decimal_centroids_and_exemplars_match_exactly(store, space, dim):
    rng = random.Random(552)

    def sample():
        return [round(rng.uniform(-1, 1), 6) for _ in range(dim)]

    for n in (0, 1, 10):
        first = {"vector": sample(), "exemplars": [sample() for _ in range(n)]}
        second = {"vector": sample(), "exemplars": [sample() for _ in range(n)]}
        best = first["exemplars"][-1] if n else first["vector"]
        vec = bio._normalize_vector([x + 0.1 for x in best], dim)
        raw = _save(store, revoked={space: {"vector": vec}}, second={space: second}, first={space: first})
        ids = ("absent", "first", "second")
        assert bridge.native_speaker_spaces(raw, ids) == {space}
        assert bridge.native_speaker_spaces(raw, ("absent",)) == set()
        result = _both(store, vec, space)
        assert result["member_id"] == "first"

        def high(ref):
            return max(sum(a*b for a, b in zip(vec, bio._normalize_vector(row, dim)))
                       for row in [ref["vector"], *ref["exemplars"]])

        top = high(first)
        assert bridge.native_neural_speaker(raw, ids, space, vec, 100.0, True, None) == (1, top, top - high(second))


@pytest.mark.parametrize("score,runner,accepted", [
    (0.559999, 0.0, False), (0.56, 0.0, True),
    (0.90, 0.814999, True), (0.90, 0.815001, False), (0.99, 0.99, False),
])
def test_score_margin_and_tie_boundaries(store, score, runner, accepted):
    _save(store, first={"sherpa512": _reference(score)}, second={"sherpa512": _reference(runner)})
    result = _both(store, _axis(512))
    assert ("member_id" in result) is accepted


def test_pitch_gate_and_conflicting_dsp_never_reassign_identity(store):
    hit = {"sherpa512": _reference(1.0)}
    _save(store, first=hit)
    for pitch in (None, 200.0):
        assert _both(store, _axis(512), pitch=pitch)["reason"] == "f0_pitch_mismatch"
    assert _both(store, _axis(512), pitch=None, required=False)["member_id"] == "first"
    _save(store, first=hit, second={"dsp64": {"vector": _axis(64, 1)}})
    denied = _both(store, _axis(512), dsp=_axis(64, 1))
    assert denied["reason"] == "ambiguous_household" and "member_id" not in denied
    assert _both(store, _axis(512), dsp=_axis(64, 2))["member_id"] == "first"
    _save(store, first=hit, second={"sherpa512": _reference(0.1)})
    assert _both(store, _axis(512), pitch=None)["member_id"] == "first"


def test_live_match_rereads_members_and_snapshot_after_inference(store, monkeypatch):
    _save(store, first={"sherpa512": _reference(1.0)})
    monkeypatch.setattr(sherpa, "extract_sherpa_vad_speech_pcm", lambda *a, **k: None)
    monkeypatch.setattr(bio, "extract_pcm16_voiceprint", lambda _: (
        _axis(64), dict(f0_median_hz=100, voiced_frames=50, pitched_frames=50, voicing_ratio=1.0)))

    def change(*args, **kwargs):
        assert kwargs["enrolled_spaces"] == {"sherpa512"}
        _save(store, second={"sherpa512": _reference(1.0)})
        store.household_settings.status.return_value["members"].pop()
        return _axis(512), "sherpa512"

    monkeypatch.setattr(sherpa, "extract_sherpa_speaker_embedding", change)
    with patch.object(store, "_decode_snapshot", wraps=store._decode_snapshot) as fallback:
        result = store.match_pcm(bytes(16000))
    # Both the neural and the final DSP lookup use the fresh snapshot directly.
    fallback.assert_not_called()
    assert result["status"] == "unconfigured" and "member_id" not in result


def test_malformed_snapshot_rejected_without_accepting_bad_vectors(store):
    raw = _save(store, first={"sherpa512": {"vector": [True] + [0.0] * 511}})
    for data in (raw, b"{}", raw[:-1], json.dumps(["EvaLocalVoiceprints/v1", {}]).encode()):
        assert bridge.native_neural_speaker(data, ("first",), "sherpa512", _axis(512), 100., True, None) is None
    with pytest.raises(ValueError):
        store.match_embedding(_axis(512))


@pytest.mark.parametrize("top,second,accepted", [
    (0.819999, 0.0, False),
    (0.82, 0.0, True),
    (0.96, 0.874999, True),
    (0.96, 0.875001, False),
    (0.96, 0.96, False),
])
def test_dsp_snapshot_preserves_thresholds_and_local_indices(store, top, second, accepted):
    def reference(score):
        return [score, math.sqrt(1 - score * score)] + [0.0] * 62

    # Active order and on-disk order intentionally differ. Ignore revoked and absent IDs.
    before = _save(store, revoked={"dsp64": {"vector": _axis(64)}},
                   second={"dsp64": {"vector": reference(second)}},
                   first={"dsp64": {"vector": reference(top)}})
    now = bio._utc_now(None)
    members = store._active_household_map(now)
    refs = [1, 0, *bio._normalize_vector(reference(top), 64),
            2, 0, *bio._normalize_vector(reference(second), 64)]
    pcm = bytes(16000)
    hit = bridge.live_speaker_score(_axis(64), 100.0, refs, pcm)
    assert hit is not None
    with patch.object(store, "_decode_snapshot", side_effect=AssertionError("unexpected Python decode")):
        live = store._match_vector(_axis(64), space="dsp64", observed_f0_hz=100.0,
                                   require_f0=True, live_pcm=pcm, now=now)
        embedded = store.match_embedding(_axis(64), now=now)
        no_pitch = store._match_vector(_axis(64), space="dsp64", require_f0=True, live_pcm=pcm, now=now)
    assert live == store._native_result(hit, tuple(members), members, "dsp64")
    assert no_pitch["reason"] == "f0_pitch_mismatch" and "member_id" not in no_pitch
    for result in (live, embedded):
        assert result.get("member_id") == ("first" if accepted else None)
        assert result["evidence_kind"] == "voice_similarity_candidate_not_authentication"
    assert store.state_file.read_bytes() == before


def test_invalid_snapshot_cannot_turn_into_a_live_identity(store):
    invalid = _save(store, first={"dsp64": {"vector": _axis(64)}},
                    second={"dsp64": {"vector": [True] + [0.0] * 63}})
    live = store._match_vector(_axis(64), space="dsp64", observed_f0_hz=100,
                               require_f0=True, live_pcm=bytes(12000), now=bio._utc_now(None))
    assert live["status"] == "unknown_voice" and "member_id" not in live
    assert store.state_file.read_bytes() == invalid


def test_escaped_identity_keeps_original_position_after_unenrolled_members(store):
    import json
    enrolled = 'josé"huis'
    raw = _save(store, **{enrolled: {"sherpa512": _reference(1.0)}})
    active = json.dumps([f"other{i}" for i in range(65)] + [enrolled]).encode("ascii")
    engine = bio._biometrics()
    assert engine.speaker_spaces(raw, active) == ["sherpa512"]
    hit = engine.speaker_score(raw, active, "sherpa512", _axis(512), 100.0, 0)
    assert hit is not None and hit[0] == 65
