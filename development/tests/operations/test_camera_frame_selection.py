"""Synthetic local detections only. No camera, model, enrolment or messaging client."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from eva.operations.camera_frames import Frame, LocalObservation, capture_person
from eva.operations.camera_identity import confirmed
from eva.operations.doorbell_reflex import DoorbellReflexController


def _face(angle=.0, *, profile: str | None = "a", role: str | None = "bekende", similarity=540000, **metrics):
    return {
        "bbox": [40, 20, 150, 140],
        "det_score": .89,
        "frontal_pose": .87,
        "sharpness": .8,
        "_embedding": [1., angle] + [0.] * 510,
        **({"member_id": profile, "person_label": profile, "status": "known_candidate",
            "similarity_ppm": similarity, "margin_ppm": 160000, "role": role}
           if profile else {"status": "unknown"}),
        **metrics,
    }


def _trial(*detections):
    frames = iter(range(len(detections)))

    def camera():
        index = next(frames)
        raw = bytes([index])
        return raw, SimpleNamespace(entity_id="camera.x", data=raw, index=index), "Test"

    def observe(raw):
        row = detections[raw[0]]
        if isinstance(row, Exception):
            raise row
        return {"faces": row}

    ctrl = cast(DoorbellReflexController, SimpleNamespace(
        face_store=SimpleNamespace(analyze_image_bytes_with_embeddings=observe)))

    def analyze(raw):
        return DoorbellReflexController._analyze_faces(ctrl, raw)

    frame, match = capture_person(camera, analyze, (0,) * (len(detections) - 1), None)
    assert frame is not None
    # Public notification and presence inputs must not include comparison material.
    assert "embedding" not in json.dumps(frame.faces)
    assert "embedding" not in repr(frame)
    assert not hasattr(frame, "vector")
    return frame, match


def test_identity_thresholds_and_malformed_public_labels():
    visitor = _face(similarity=600000, margin_ppm=90000)
    assert confirmed([visitor]) is visitor
    assert confirmed([dict(visitor, similarity_ppm=599999)]) is None
    weak = _face(similarity=340000, margin_ppm=65000)
    assert confirmed([visitor], [weak]) is None
    current = dict(weak, role="gezin")
    prior = dict(current, similarity_ppm=460000, margin_ppm=90000)
    assert confirmed([current], [prior]) is current
    for changes in ({"member_id": " "}, {"person_label": " "}, {"sharpness": True},
                    {"member_id": "\x1c"}, {"person_label": "\x1f"},
                    {"similarity_ppm": 600000.0}, {"bbox": [False, 0, 100, 100]}):
        assert confirmed([dict(visitor, **changes)]) is None


def test_six_shots_return_the_sharpest_supported_profile_with_its_own_exact_photo():
    selected, name = _trial([], [_face(.1, sharpness=.1)], [_face(.3, similarity=660000, sharpness=.6)],
                            RuntimeError(), [_face(.6, sharpness=.98)], [_face(.4, frontal_pose=.3)])
    assert name is not None and name is selected.faces[0] and name["member_id"] == "a"
    assert selected.snapshot.index == 4 and selected.snapshot.data == selected.data == bytes([4])
    assert not selected.unknown
    assert "_embedding" not in name


def test_known_match_cannot_be_attached_to_a_sharper_unmatched_photo():
    selected, name = _trial([_face(.4, profile=None, sharpness=1)], [_face(.2)], [_face(.65, sharpness=.97)])
    assert selected.snapshot.index == 2 and name is selected.faces[0] and not selected.unknown


@pytest.mark.parametrize("other", [
    _face(.12, profile="b"),
    _face(.33, role="gezin"),
    _face(8., profile=None),
    _face(8.),
])
def test_even_two_good_votes_cannot_override_a_conflicting_subject_or_role(other):
    selected, name = _trial([_face(-.3)], [_face(.1)], [other])
    assert name is None and not selected.unknown


def test_same_profile_but_different_faces_never_produces_a_name():
    selected, name = _trial([_face(-1., similarity=810000)], [_face(1., similarity=810000)])
    assert name is None and not selected.unknown


@pytest.mark.parametrize("angle", [0, .01, .05])
def test_reencoded_or_near_identical_faces_do_not_vote_twice(angle):
    selected, name = _trial([_face(0, sharpness=.6)], [_face(angle, sharpness=.95)])
    assert selected.snapshot.index == 1 and name is None


def test_two_weak_resident_matches_are_not_a_strong_match():
    _, name = _trial([_face(.1, role="gezin", similarity=355000)],
                     [_face(.35, role="gezin", similarity=350000)])
    assert name is None
    _, good = _trial([_face(.1, role="gezin", similarity=355000)],
                     [_face(.35, role="gezin", similarity=550000)])
    assert good and good["role"] == "gezin"


def test_an_actual_single_doorbell_still_keeps_its_strong_match():
    _, name = _trial([_face(similarity=810000)])
    assert name and name["member_id"] == "a"
    _, unsupported = _trial([_face(similarity=810000)], [], TimeoutError())
    assert unsupported is None


def test_only_the_best_clear_unknown_can_reach_the_existing_private_ledger():
    selected, name = _trial([_face(.15, profile=None)], [_face(.38, profile=None, sharpness=.95)])
    assert selected.snapshot.index == 1 and name is None
    assert len(selected.unknown) == 1 and selected.unknown[0][1] is selected.faces[0]
    assert "_embedding" not in selected.unknown[0][1]
    result = LocalObservation({"profiles_ready": False, "faces": [_face(.2, profile=None)]})
    assert not result.unknown and "_embedding" not in result.faces[0]


@pytest.mark.parametrize("changes", [
    {"bbox": [0, 0, 12, 12]}, {"bbox": [0, "x", 30, 30]}, {"det_score": float("nan")},
    {"sharpness": None}, {"frontal_pose": 1.1}, {"det_score": True},
])
def test_invalid_or_unusable_measurements_cannot_confirm_a_person(changes):
    face = _face(similarity=720000, **changes)
    assert Frame(b"test", None, "A", [face], []).quality() == 0
    assert not confirmed([face])


def test_broken_embedding_cannot_support_a_match_or_leak_into_a_result():
    selected, name = _trial([_face(_embedding=[0] * 512)], [_face(.5, similarity=720000)])
    assert name is None and not selected.unknown


def test_repeated_shutter_camera_switch_and_mismatched_bytes_are_not_evidence():
    snapshots = iter([
        (b"real", SimpleNamespace(entity_id="camera.a", data=b"real"), "Yard"),
        (b"real", SimpleNamespace(entity_id="camera.a", data=b"real"), "Yard"),
        (b"other", SimpleNamespace(entity_id="camera.b", data=b"other"), "Yard"),
        (b"new", SimpleNamespace(entity_id="camera.a", data=b"old"), "Yard"),
    ])
    analyze = Mock(return_value=LocalObservation({"faces": [_face(similarity=720000)]}))
    selected, name = capture_person(lambda: next(snapshots), analyze, (0,) * 5, None)
    assert selected is not None and selected.data == b"real" and name is None
    analyze.assert_called_once_with(b"real")


def test_stop_while_running_inference_discards_the_series_and_skips_queued_inferences():
    stop, captured = Event(), Event()
    frames = iter(range(6))

    def capture():
        index = next(frames)
        if index == 5:
            captured.set()
        return bytes([index]), index, "Camera"

    calls = []

    def analyze(raw):
        calls.append(raw)
        assert captured.wait(1)
        stop.set()
        return LocalObservation({"faces": [_face(similarity=720000)]})

    assert capture_person(capture, analyze, (0,) * 5, stop) == (None, None)
    assert calls == [bytes([0])]


def test_small_sharp_edge_does_not_replace_a_detailed_frontal_face():
    selected, name = _trial([_face(.1, bbox=[1, 1, 41, 41], sharpness=1., frontal_pose=1., det_score=1.)],
                            [_face(.55, sharpness=.8)])
    assert selected.snapshot.index == 1 and name is selected.faces[0]


def test_guest_or_unassigned_face_is_not_an_enrolled_profile():
    for role in ("guest", "", None):
        selected, name = _trial([_face(.1, role=role)], [_face(.55, role=role)])
        assert selected is not None and name is None


def test_a_weaker_resident_match_can_support_but_not_replace_the_clear_photo():
    selected, name = _trial([_face(.1, role="gezin", similarity=355000, sharpness=.99)],
                            [_face(.35, role="gezin", similarity=580000, sharpness=.78)])
    assert selected.snapshot.index == 1 and name is selected.faces[0]


def test_an_event_series_never_accepts_one_candidate_without_any_quality_measurements():
    candidate = {"status": "known_candidate", "member_id": "a", "person_label": "a",
                 "role": "gezin", "similarity_ppm": 800000}
    _, name = _trial([], [candidate], [])
    assert name is None


@pytest.mark.parametrize("missing", ["bbox", "det_score", "sharpness", "frontal_pose", "margin_ppm"])
def test_a_resident_also_needs_complete_measurements_on_a_single_frame(missing):
    candidate = _face(similarity=810000, role="gezin")
    del candidate[missing]
    _, named = _trial([candidate])
    assert named is None


def test_a_burst_requires_two_independently_comparable_faces():
    candidates = [_face(angle, role="gezin", similarity=810000) for angle in (.1, .6)]
    for face in candidates:
        del face["_embedding"]
    _, named = _trial([candidates[0]], [candidates[1]])
    assert named is None


@pytest.mark.parametrize("flag", ["models_ready", "profiles_ready"])
def test_unavailable_local_matcher_cannot_supply_a_name_or_an_enrolment(flag):
    for profile in ("a", None):
        observation = LocalObservation({flag: False, "faces": [_face(profile=profile, similarity=810000)]})
        assert not confirmed(observation.faces) and not observation.unknown


def test_delayed_retry_never_substitutes_a_label_for_missing_evidence():
    frames = iter([(b"first", 1, "X"), (b"next", 2, "X")])
    candidate = {"status": "known_candidate", "member_id": "a", "person_label": "a",
                 "role": "gezin", "similarity_ppm": 800000}
    _, named = capture_person(frames.__next__, lambda raw: (
        [candidate] if raw == b"next" else [], []), (.001,), None)
    assert named is None


@pytest.mark.parametrize("changes", [
    {"sharpness": None}, {"margin_ppm": None}, {"member_id": ""}, {"role": "gast"},
    {"role": "bekende", "similarity_ppm": 550000}, {"group": True}, {"unavailable": True},
])
def test_requested_photo_with_weak_evidence_keeps_names_out_of_saved_and_returned_text(monkeypatch, changes):
    from datetime import UTC, datetime
    from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
    from eva.operations import local_face_enrollment

    camera = CameraPhotoConversationActions(lambda: None)
    snap = SimpleNamespace(data=b"synthetic-camera", entity_id="camera.example", content_type="image/jpeg")
    monkeypatch.setattr(camera, "_upgrade_snapshot_highres", lambda *_a, **_kw: (snap, "Test", False))
    face = _face(profile="FictieveNaam", similarity=810000, role="gezin")
    face.update({k: v for k, v in changes.items() if k not in ("group", "unavailable")})
    del face["_embedding"]
    store = Mock()
    faces = [face, {"status": "unknown"}] if changes.get("group") else [face]
    store.analyze_image_bytes.return_value = {"models_ready": not changes.get("unavailable"), "faces": faces}
    monkeypatch.setattr(local_face_enrollment, "LocalFaceEnrollmentStore", lambda: store)
    vision, buf = Mock(), Mock()
    vision.analyze_frame.return_value.summary_nl = "Er staat iemand voor de deur."
    buf.record_snapshot.return_value = {"captured_at": "2026-08-31T12:00:00Z"}
    result = camera._inspect_snapshot_with_face_and_vision(
        snap, "Test", vision=vision, buf=buf, prompt_q=None, now=datetime.now(UTC))
    assert result["unknown_faces"] == result["faces_detected"] == len(faces)
    assert "recognized_people" not in result and "face_matches" not in result
    assert "FictieveNaam" not in json.dumps(result)
    assert "FictieveNaam" not in buf.record_snapshot.call_args.kwargs["scene_description"]
