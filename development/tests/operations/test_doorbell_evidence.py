"""Doorbell effects require fresh observations. No device or network access in this suite."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.operations import doorbell_reflex as bell
from eva.operations.doorbell_evidence import door_trigger, fresh_transition, package_readings, visual_evidence

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
STAMP = NOW.isoformat()
OLD = (NOW - timedelta(hours=5)).isoformat()
FUTURE = (NOW + timedelta(minutes=5)).isoformat()
CONFIG = "switch.front_doorbell_detections_package"
EVENT = "event.entry_front_doorbell_package"
DETECTOR = "binary_sensor.front_doorbell_package_detected"
PERSON = "binary_sensor.front_doorbell_person_detected"
COURIER = "BEZORGER MET PAKKET"


def test_package_camera_names_are_not_a_package_event():
    for entity in (
        CONFIG, "binary_sensor.front_doorbell_detections_package",
        "camera.front_doorbell_package_camera", "binary_sensor.front_doorbell_package_camera_motion",
        "binary_sensor.front_doorbell_package_camera_person_detected", "event.front_doorbell_package_camera_motion",
        "event.front_doorbell_package_camera_speaking", "binary_sensor.deurbel_pakket_camera_beweging",
        "media_player.front_doorbell_package_camera", "binary_sensor.yard_package_detected",
    ):
        assert bell.DoorbellReflexController.classify_trigger_entity(entity) != "package"
        assert not fresh_transition(entity, "off", dict(state="on", last_changed=STAMP), now=NOW)
    assert door_trigger(PERSON) == "person"
    assert door_trigger(EVENT) == door_trigger(DETECTOR) == "package"
    assert door_trigger("binary_sensor.voordeur_pakket_gedetecteerd") == "package"


@pytest.mark.parametrize("old, state, changed, expected", [
    ("off", "on", STAMP, True), ("off", "on", OLD, False), ("off", "on", FUTURE, False),
    ("off", "on", "", False), ("off", "on", "2026-12-12T12:00", False), ("", "on", STAMP, False),
    ("unknown", "on", STAMP, False), ("unavailable", "on", STAMP, False),
    ("on", "on", STAMP, False), ("on", "off", STAMP, False),
])
def test_detection_requires_a_fresh_rising_edge(old, state, changed, expected):
    row = dict(state=state, last_changed=changed, last_updated=STAMP)
    assert fresh_transition(DETECTOR, old, row, now=NOW) is expected


def test_timestamped_package_event_checks_occurrence_and_state_change():
    event = dict(entity_id=EVENT, state=STAMP, last_changed=STAMP, attributes={"event_type": "package"})
    assert fresh_transition(EVENT, "unknown", event, now=NOW)
    assert fresh_transition(EVENT, OLD, event, now=NOW)
    assert not fresh_transition(EVENT, "", event, now=NOW)
    assert not fresh_transition(EVENT, "unavailable", event, now=NOW)
    assert not fresh_transition(EVENT, STAMP, event, now=NOW)
    for update in (dict(state=OLD), dict(state="unknown"), dict(state=FUTURE), dict(last_changed=OLD),
                   dict(last_changed=None), dict(attributes={"restored": True}),
                   dict(attributes={"event_type": "motion"}), dict(entity_id="event.other_doorbell_package")):
        assert not fresh_transition(EVENT, "unknown", {**event, **update}, now=NOW)
    assert fresh_transition("event.front_doorbell_doorbell", OLD, dict(state=STAMP, last_changed=STAMP), now=NOW)


@pytest.mark.parametrize("phrase", [
    "Geen pakket of bezorger te zien.", "Het is mogelijk een pakketbezorger met een doos.",
    "Een pakketbezorger met een doos? Nee.", "Een lege doos.", "DHL", "UPS",
    "Geen bezorger met pakket.", "Een postbode zonder pakket.", "Er staat een buurman met een doos.",
    "Gisteren was er een bezorger met een pakket.", "Op de doos staat BEZORGER MET PAKKET.",
    "Pakket in beeld lijkt onwaarschijnlijk.", "ONBEVESTIGD", "",
])
def test_uncertainty_or_a_keyword_does_not_authorize_delivery(phrase):
    assert visual_evidence(phrase) == "unconfirmed"


@pytest.fixture
def device(tmp_path, monkeypatch):
    state = [
        dict(entity_id="person.test", state="not_home"),
        dict(entity_id=CONFIG, state="on", last_changed=OLD),
        dict(entity_id=EVENT, state="unknown", last_changed=OLD),
        dict(entity_id="camera.front_doorbell_high", state="idle"),
        dict(entity_id="media_player.front_doorbell_speaker", state="idle"),
        dict(entity_id="text.front_doorbell_message", state="WELCOME"),
    ]
    snap = SimpleNamespace(data=b"main", retrieved_at=datetime.now(UTC))
    camera = Mock(return_value=(snap, "Test"))
    vision = Mock(return_value="ONBEVESTIGD")
    controller = bell.DoorbellReflexController(
        ha_url="unused", ha_token="unused", mp_dir=tmp_path, snapshot_capturer=camera,
        highres_capturer=Mock(return_value=None), vision_analyzer=vision)
    services, speaker, wall, telegram = Mock(return_value=False), Mock(return_value=False), Mock(), Mock(return_value=1)
    monkeypatch.setattr(bell, "ha_list_all_states", lambda *_: state)
    monkeypatch.setattr(bell, "ha_invoke_service", services)
    monkeypatch.setattr(bell, "_append_wall_proactive_alert", wall)
    monkeypatch.setattr(controller, "_analyze_faces", Mock(return_value=([], [])))
    monkeypatch.setattr(controller, "_record_snapshot_and_ask", Mock())
    monkeypatch.setattr(controller, "_notify_household_telegram", telegram)
    monkeypatch.setattr(controller, "speak_on_doorbell", speaker)
    return SimpleNamespace(ctrl=controller, state=state, vision=vision, camera=camera, snap=snap,
                           services=services, speaker=speaker, wall=wall, telegram=telegram)


def test_late_home_presence_and_enabled_setting_never_mean_a_delivery(device):
    # The resident has not yet been marked 'home'. The setting has been enabled for hours.
    device.vision.return_value = COURIER
    outcome = device.ctrl.handle_trigger("person", entity_id=PERSON)
    device.state[0]["state"] = "home"
    assert outcome["status"] == "away_person_observed" and not outcome["is_courier"]
    device.vision.assert_not_called()
    for sink in (device.wall, device.services, device.speaker, device.telegram):
        sink.assert_not_called()
    assert not device.ctrl._courier_followup_active


@pytest.mark.parametrize("presence", ["home", "not_home", "unavailable", "unknown", None])
def test_ring_without_package_is_always_neutral(device, presence):
    if presence is None:
        device.state.pop(0)
    else:
        device.state[0]["state"] = presence
    device.vision.return_value = "Geen pakket of bezorger te zien."
    result = device.ctrl.handle_trigger("ring")
    assert result["is_courier"] is False
    assert device.wall.call_args.kwargs["text"] == device.telegram.call_args.args[0]
    assert "aangebeld" in device.telegram.call_args.args[0]
    for output in (device.wall.call_args.kwargs["text"], device.speaker.call_args.args[1]):
        assert all(w not in output.lower() for w in ("pakket", "bezorger", "schuur", "iemand aan", "thuis"))
    device.services.assert_not_called()
    assert not device.ctrl._courier_followup_active


@pytest.mark.parametrize("evidence", ["missing", "stale", "negative", "failure"])
def test_even_an_explicit_package_event_cannot_substitute_for_current_visual_evidence(device, evidence):
    device.vision.return_value = COURIER
    if evidence == "missing":
        device.snap.data = b""
    elif evidence == "stale":
        device.snap.retrieved_at -= timedelta(minutes=20)
    elif evidence == "negative":
        device.vision.return_value = "Een bezoeker met een paraplu."
    else:
        device.vision.side_effect = TimeoutError
    assert device.ctrl.handle_trigger("package", entity_id=EVENT)["status"] == "unconfirmed_package"
    for sink in (device.wall, device.services, device.speaker, device.telegram):
        sink.assert_not_called()
    assert not device.ctrl._courier_followup_active


def test_package_lens_cannot_identify_or_instruct_a_courier(device):
    device.state.append(dict(entity_id="camera.front_doorbell_package_camera", state="idle"))
    floor = SimpleNamespace(data=b"floor", retrieved_at=datetime.now(UTC))
    device.camera.side_effect = [(device.snap, "Main"), (floor, "Floor")]
    device.vision.side_effect = ["ONBEVESTIGD", "PAKKET IN BEELD"]
    result = device.ctrl.handle_trigger("package", entity_id=EVENT)
    assert result["status"] == "parcel_seen" and not result["is_courier"]
    assert device.telegram.call_args.kwargs["image_bytes"] == floor.data
    assert "bezorger" not in device.wall.call_args.kwargs["text"]
    device.services.assert_not_called()
    device.speaker.assert_not_called()


def test_unknown_presence_never_triggers_a_dropoff_instruction(device):
    device.state[0]["state"] = "unknown"
    device.vision.return_value = COURIER
    result = device.ctrl.handle_trigger("ring")
    assert result["is_courier"] is True
    assert "schuur" not in device.speaker.call_args.args[1]
    device.services.assert_not_called()
    assert not device.ctrl._courier_followup_active


def test_failed_playback_not_reported_as_success(device):
    device.vision.return_value = COURIER
    result = device.ctrl.handle_trigger("package", entity_id=EVENT, followup_max_wait_s=0)
    assert "schuur" in device.speaker.call_args.args[1]
    assert result["status"] == "away_courier_observed" and not result["spoken"]
    assert device.wall.call_args.kwargs["text"] == device.telegram.call_args.args[0]
    assert device.telegram.call_args.args[0] == "📦 Er staat een bezorger met een pakket bij de voordeur."


def test_protect_event_types_separate_a_ring_from_an_actual_package():
    entity = "event.entry_model_doorbell_pro_package"
    package = dict(entity_id=entity, state=STAMP, last_changed=STAMP, attributes={"event_type": "detected"})
    assert fresh_transition(entity, "unknown", package, now=NOW)
    assert package_readings([package], "camera.model_doorbell_pro_package_camera") == {entity: package}
    assert not package_readings([package], "camera.other_doorbell_pro_package_camera")
    ring = "event.model_doorbell_pro_doorbell"
    for kind in ("motion", "audio", "person", "detected", "ring"):
        event = dict(entity_id=ring, state=STAMP, last_changed=STAMP, attributes={"event_type": kind})
        assert fresh_transition(ring, OLD, event, now=NOW) == (kind == "ring")


def test_late_image_cannot_delay_a_second_ring_or_produce_a_late_decision():
    import threading
    gate = bell.RingObservation()
    release = threading.Event()
    started = threading.Event()

    def slow():
        started.set()
        release.wait(3)
        return "courier"

    try:
        assert gate.check(slow, timeout=0.01) == "unconfirmed"
        assert started.wait(1)
        assert gate.check(lambda: "courier") == "unconfirmed"
    finally:
        release.set()


def test_followup_requires_a_new_delivery_transition_on_the_same_camera():
    row = dict(entity_id=DETECTOR, state="on", last_changed=STAMP)
    readings = package_readings([row, dict(entity_id=CONFIG), dict(entity_id=PERSON),
                                 dict(entity_id="binary_sensor.other_doorbell_package_detected"),
                                 dict(entity_id="binary_sensor.front_doorbell_package_camera_motion")],
                                "camera.front_doorbell_high")
    assert readings == {DETECTOR: row}
    assert not fresh_transition(DETECTOR, "off", row, now=NOW, since=NOW)
    assert fresh_transition(DETECTOR, "off", row, now=NOW, since=NOW - timedelta(seconds=1))
