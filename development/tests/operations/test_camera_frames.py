from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from eva.operations.camera_frames import Frame, LocalObservation, capture_person, choose
from eva.operations import doorbell_reflex as reflex


def face(name="A", score=580000, **attrs):
    return dict(dict(status="known_candidate", member_id=name, person_label=name, role="bekende",
                     similarity_ppm=score, margin_ppm=125000, bbox=[5, 5, 105, 105],
                     det_score=.9, sharpness=.8, frontal_pose=.9), **attrs)


def frame(n, *faces):
    return Frame(bytes([n]), n, "Garden", list(faces), [])


def test_second_shutter_does_not_wait_for_model():
    second = Event()
    idx = iter([1, 2, 3])
    overlap = []

    def capture():
        n = next(idx)
        if n == 2:
            second.set()
        return bytes([n]), n, "Garden"

    def analyze(raw):
        if raw == bytes([1]):
            overlap.append(second.wait(2))
            return [], []
        item = face(sharpness=.95 if raw == bytes([3]) else .52, _embedding=[1., raw[0] / 5] + [0.] * 510)
        return LocalObservation({"faces": [item]})

    best, named = capture_person(capture, analyze, (.01, .02), None)
    assert overlap == [True]
    assert best is not None
    assert best.snapshot == 3 and named is best.faces[0] and best.data == bytes([3])


def test_failure_cached_frame_and_camera_change_are_not_confirmation():
    capture = Mock(side_effect=[TimeoutError(), (b'a', 2, "A"), (b'a', 3, "A"), (b'b', 4, "B")])
    analyze = Mock(return_value=([face()], []))
    best, named = capture_person(capture, analyze, (0, 0, 0), None)
    assert best is not None
    assert best.snapshot == 2 and named is None
    analyze.assert_called_once_with(b'a')


def test_cancel_between_frames():
    stop = Event()

    def capture():
        stop.set()
        return b'a', 1, "A"

    assert capture_person(capture, lambda _: ([face(score=780000)], []), (.2,), stop) == (None, None)


@pytest.mark.parametrize("other", [[face("B")], [face(), face("B")]])
def test_conflicting_people_cannot_produce_a_name_or_question(other):
    first = frame(1, face(score=700000))
    unknown = frame(2, face(status="unknown", sharpness=1))
    unknown.unknown = [object()]
    selected, named = choose([first, unknown, frame(3, *other)])
    assert selected is not None
    assert named is None and not selected.unknown


def test_keep_best_unknown_even_without_match():
    good = frame(3, face(status="unknown"))
    good.unknown = [object()]
    selected, named = choose([frame(1), frame(2, face(frontal_pose=.15)), good])
    assert selected is good and named is None


@pytest.mark.parametrize("faces", [[], [face(frontal_pose=.15)], [face(det_score=.55)], [face(sharpness=.2)]])
def test_bad_capture_never_delivered_or_archived(tmp_path, faces):
    biometrics = Mock()
    ctrl = reflex.DoorbellReflexController(ha_url="unused", ha_token="unused", mp_dir=tmp_path,
        face_store=Mock(), biometrics=biometrics, highres_capturer=Mock(return_value=(b'\xff\xd8\xffabc', 'image/jpeg', 'Test')))
    ctrl._analyze_faces = Mock(return_value=(faces, []))
    ctrl._record_snapshot_and_ask = Mock()
    ctrl._notify_household_telegram = Mock(return_value=0)
    with patch.object(reflex, "ha_list_all_states", return_value=[dict(entity_id="person.test", state="not_home")]):
        result = ctrl.handle_camera_person_trigger(entity_id="binary_sensor.test_person", burst_offsets=(0, 0))
    assert result["status"] == "camera_away_person_notified"
    assert ctrl._notify_household_telegram.call_args.kwargs["image_bytes"] is None
    ctrl._record_snapshot_and_ask.assert_not_called()
    biometrics.observe_camera_frame.assert_not_called()


def test_bell_supersedes_motion_and_uses_one_shot_even_without_faces(tmp_path):
    snap = Mock(return_value=(SimpleNamespace(data=b'abc'), "Door"))
    ctrl = reflex.DoorbellReflexController(ha_url="unused", ha_token="unused", mp_dir=tmp_path,
        snapshot_capturer=snap, highres_capturer=Mock(return_value=None), vision_analyzer=lambda _: "")
    ctrl.discover_doorbell_topology = Mock(return_value=dict(speaker_entity_id="", lcd_text_entity_id="",
        tts_engine_id="", someone_home=True, main_camera_id="camera.test", package_recent=False))
    ctrl._analyze_faces = Mock(return_value=([], []))
    ctrl._record_snapshot_and_ask = Mock()
    ctrl._dispatch_parallel = Mock(return_value=(1, ""))
    original = ctrl._capture_snapshot

    def grab(**kwargs):
        ctrl._capture_snapshot = original
        assert ctrl.handle_trigger("ring", burst_offsets=(0, 0))["status"] == "someone_home_notified"
        assert original.call_count == 1
        return original(**kwargs)

    ctrl._capture_snapshot = grab
    assert ctrl.handle_trigger("person", burst_offsets=(0, 0))["status"] == "superseded"
    ctrl._dispatch_parallel.assert_called_once()
    ctrl._record_snapshot_and_ask.assert_called_once()

    assert ctrl.handle_trigger("person")["status"] == "superseded"
    ctrl._dispatch_parallel.assert_called_once()


def test_motion_before_a_resident_arrives_never_dispatches_a_courier_instruction(tmp_path):
    vision = Mock(return_value="BEZORGER MET PAKKET")
    ctrl = reflex.DoorbellReflexController(ha_url="unused", ha_token="unused", mp_dir=tmp_path,
        snapshot_capturer=Mock(return_value=(SimpleNamespace(data=b'abc'), "Door")),
        highres_capturer=Mock(return_value=None), vision_analyzer=vision)
    ctrl.discover_doorbell_topology = Mock(return_value=dict(speaker_entity_id="", lcd_text_entity_id="",
        tts_engine_id="", someone_home=False, main_camera_id="camera.test", package_recent=True))
    ctrl._analyze_faces = Mock(return_value=([], []))
    ctrl._record_snapshot_and_ask = Mock()
    ctrl._dispatch_parallel = Mock(return_value=(1, ""))
    assert ctrl.handle_trigger("person", followup_max_wait_s=0)["status"] == "away_person_observed"
    vision.assert_not_called()
    ctrl._dispatch_parallel.assert_not_called()
    ctrl._record_snapshot_and_ask.assert_not_called()


def test_invalid_highres_uses_same_camera_fallback(tmp_path):
    snap = SimpleNamespace(data=b"jpeg-from-ha")
    ctrl = reflex.DoorbellReflexController(ha_url="unused", ha_token="unused", mp_dir=tmp_path,
        snapshot_capturer=Mock(return_value=(snap, "Garden")),
        highres_capturer=Mock(return_value=(b"invalid", "image/jpeg", "Garden")))
    ctrl._resolve_camera_for_sensor = Mock(return_value=("camera.fixture", "Garden"))
    ctrl._analyze_faces = Mock(return_value=([face(score=780000)], []))
    ctrl._record_snapshot_and_ask = Mock()
    ctrl._notify_household_telegram = Mock(return_value=1)
    with patch.object(reflex, "ha_list_all_states", return_value=[]):
        ctrl.handle_camera_person_trigger(entity_id="binary_sensor.test_person")
    ctrl._analyze_faces.assert_called_once_with(snap.data)
    assert ctrl._record_snapshot_and_ask.call_args.args == (snap, snap.data)
    assert ctrl._notify_household_telegram.call_args.kwargs["image_bytes"] == snap.data
