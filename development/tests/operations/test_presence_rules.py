"""Cross-source privacy and notification decisions, without outside devices."""
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from eva.application.biometric_presence import BiometricPresenceFusion
from eva.operations.doorbell_reflex import DoorbellReflexController
from eva.application.task_runtime import engine

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
MEMBER = dict(status="household_voice_candidate", member_id="one",
              display_name="Test", similarity_ppm=920000, margin_ppm=120000)


def test_shield_entering_during_storage_read_hides_both_candidates_and_visitors(tmp_path):
    fusion = BiometricPresenceFusion(tmp_path, Mock())
    fusion.apply_voice_match(MEMBER, now=NOW)
    fusion.list_visitors = Mock(return_value=[{"visitor_id": "private"}])

    def summary(**_):
        fusion.apply_voice_match({"status": "unknown_voice"}, now=NOW)
        return {}

    fusion.speaker.status_summary = summary
    view = fusion.snapshot(now=NOW)
    assert view["privacy_shield_reason"] == "unknown_voice_present"
    assert view["household_candidate"] is None
    assert view["visitors_review"] == []
    assert not view["gaze_to_talk_active"]


def test_future_or_expired_observation_never_names_someone(tmp_path):
    fusion = BiometricPresenceFusion(tmp_path, Mock())
    fusion.speaker.status_summary = lambda **_: {}
    fusion.apply_voice_match(MEMBER, now=NOW)
    for seconds in (-1, 91):
        assert fusion.snapshot(now=NOW + timedelta(seconds=seconds))["household_candidate"] is None
    assert fusion.snapshot(now=NOW + timedelta(seconds=90))["household_candidate"]["member_id"] == "one"


def test_repeated_motion_cannot_displace_a_new_ring_or_ongoing_cooldown(tmp_path):
    ctrl = DoorbellReflexController(ha_url="unused", ha_token="unused", mp_dir=tmp_path)
    reserve = engine().presence_reserve
    assert reserve(ctrl, "person", "", 100.0) is None
    assert reserve(ctrl, "ring", "", 101.0) is None
    assert reserve(ctrl, "person", "", 102.0)["status"] == "superseded"
    assert reserve(ctrl, "ring", "", 112.9)["status"] == "debounced"
    assert reserve(ctrl, "person", "", 113.0)["status"] == "debounced"
    assert reserve(ctrl, "person", "", 190.0) is None


def test_camera_selection_abstains_on_equal_scores(tmp_path):
    ctrl = DoorbellReflexController(ha_url="unused", ha_token="unused", mp_dir=tmp_path)
    states = [dict(entity_id="camera.garden_" + k, state="idle",
                   attributes={"friendly_name": "Garden"}) for k in ("east", "west")]
    assert not ctrl._resolve_camera_for_sensor(
        "binary_sensor.garden_person_detected", "Garden Person detected", states)[0]


@pytest.mark.parametrize("role", ["gast", "familie_extern", "bekende"])
def test_only_the_selected_resident_carries_indoor_evidence(role):
    resident = dict(role="gezin", member_id="one", status="known_candidate", person_label="Test")
    guest = dict(resident, role=role)
    known = engine().presence_resident
    assert known([resident, guest], guest) is None
    assert known([resident, guest], dict(resident)) is None
    assert known([resident, guest], resident) == {"status": "known_candidate", "person_label": "Test"}


def test_general_camera_kind_cannot_open_an_unrelated_doorbell_camera(tmp_path):
    capture = Mock()
    ctrl = DoorbellReflexController(ha_url="unused", ha_token="unused", mp_dir=tmp_path,
                                     snapshot_capturer=capture)
    ctrl.discover_doorbell_topology = Mock(side_effect=AssertionError("unexpected discovery"))
    assert ctrl.handle_trigger("camera_person") == {"status": "ignored", "trigger": "camera_person"}
    capture.assert_not_called()
