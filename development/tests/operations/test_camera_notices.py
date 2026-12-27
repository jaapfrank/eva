"""Camera notifications carry human wording, while private receipts carry identity."""
from unittest.mock import Mock, patch

import pytest

from eva.operations import doorbell_reflex as reflex
from eva.operations import doorbell_tts_ring as delivery
from eva.operations.camera_frames import Frame
from eva.operations.unknown_face_ledger import who_is_this_text


@pytest.mark.parametrize(("camera", "question"), [
    ("G5 tuin High resolution channel 2", "Wie is dat in de tuin?"),
    ("G4 Doorbell Pro PoE High resolution channel", "Wie is dat bij de deur?"),
    ("Tuincamera", "Wie is dat in de tuin?"),
    ("binary_sensor.g5_schuur_person_detected_2", "Wie is dat bij de schuur?"),
    ("camera.g5_oprit_high", "Wie is dat op de oprit?"),
    ("Op het pad naast de garage", "Wie is dat op het pad naast de garage?"),
    ("De voordeur", "Wie is dat bij de voordeur?"),
    ("G5 Turret Ultra", "Wie is dat?"),
    ("binary_sensor.device_123_person", "Wie is dat?"),
    ("", "Wie is dat?"),
])
def test_question_names_a_place_without_technical_instructions(camera, question):
    assert who_is_this_text(camera, snapshot_id="snap_" + "a" * 24) == question


@pytest.mark.parametrize("known", [True, False])
def test_sighting_is_tentative_and_has_no_profile_instructions(tmp_path, known):
    ctrl = reflex.DoorbellReflexController(
        ha_url="unused", ha_token="unused", mp_dir=tmp_path, face_store=Mock(), biometrics=Mock(),
    )
    face = {"person_label": "Mika", "role": "bekende", "member_id": "p"}
    frame = Frame(b"test", object(), "G5 Oprit High resolution channel", [face] if known else [], [])
    with (
        patch.object(reflex, "ha_list_all_states", return_value=[dict(entity_id="person.test", state="not_home")]),
        patch.object(reflex, "select_person", return_value=(frame, face if known else None)),
        patch.object(ctrl, "_record_snapshot_and_ask"),
        patch.object(ctrl, "_notify_household_telegram", return_value=1) as telegram,
        patch.object(reflex, "_append_wall_proactive_alert") as wall,
    ):
        ctrl.handle_camera_person_trigger(entity_id="binary_sensor.g5_oprit_person")
    expected = ("Volgens mij zag ik Mika op de oprit." if known
                else "Er lijkt iemand op de oprit te zijn. Ik kan niet goed zien wie.")
    telegram.assert_called_once_with(expected, image_bytes=frame.data if known else None)
    assert wall.call_args.kwargs["text"] == expected


@pytest.mark.parametrize("members", [
    [],
    [("gezin", "active", 701)],
    [("gezinshoofd", "paused", 701)],
    [("gezinshoofd", "active", 701), ("gezin", "active", 701)],
    [("gezinshoofd", "active", 701), ("gezinshoofd", "active", 702)],
])
def test_no_identification_question_to_unverified_or_ambiguous_destinations(monkeypatch, members):
    monkeypatch.setenv("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "701")
    status = {"members": [{"role": role, "status": state, "telegram_user_id": uid}
                          for role, state, uid in members]}
    with patch.object(delivery, "TelegramBotApiAdapter") as api:
        assert delivery.notify_household_telegram(
            bot_token="test", household_status=status, text="Wie is dat?", image_bytes=b"x" * 300,
            roles=frozenset({"gezinshoofd"}),
        ) == 0
    api.assert_not_called()
