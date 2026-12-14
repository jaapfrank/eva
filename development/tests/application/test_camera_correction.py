"""Verify the original receipt, not a caption, recent image or guessed identity."""
from datetime import datetime, UTC
import json
from unittest.mock import Mock

import pytest

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
from eva.adapters.connectors.telegram import _private_quotation
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_ingress import TelegramInboundMessage
from eva.bootstrap import camera_correction as correction
from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter
from eva.operations.camera_identity import confirmed
from eva.operations.camera_photo_receipts import record_camera_photo
from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore


def visitor(score, **kwargs):
    return {"bbox": [1, 1, 80, 80], "det_score": .85, "sharpness": .75, "frontal_pose": .8,
            "member_id": "example", "person_label": "Someone", "role": "bekende",
            "status": "known_candidate", "similarity_ppm": score, "margin_ppm": 160000, **kwargs}


def test_visitor_name_requires_separation_quality_and_single_subject():
    candidate = visitor(370000)
    assert not confirmed([candidate])
    assert not confirmed([candidate], [candidate])
    assert not confirmed([visitor(550000)])
    assert not confirmed([visitor(650000, frontal_pose=0.1)])
    assert not confirmed([visitor(700000), {"status": "unknown"}])
    assert not confirmed([visitor(700000)], [visitor(520000, member_id="different")])
    assert not confirmed([visitor(750000, margin_ppm=60000)])
    assert confirmed([visitor(520000)], [visitor(490000)]) == visitor(520000)
    assert confirmed([visitor(680000)]) == visitor(680000)


@pytest.fixture
def photo(tmp_path, monkeypatch):
    sender = dict(member_id="p1", principal_id="owner", principal_binding_id="bound",
                  status="active", telegram_user_id=777, display_name="Sam", role="gezinshoofd")
    other = dict(member_id="p2", status="active", display_name="Robin", role="gezin")
    status = {"contract": "EvaHouseholdHeadState/v1", "members": [sender, other]}
    settings = tmp_path / "household-head-state.json"
    settings.write_text(json.dumps(status))
    settings.chmod(0o600)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(correction.HouseholdHeadSettings, "status", lambda *a, **k: status)
    monkeypatch.setattr(correction, "_member", lambda *a: (tmp_path, "owner", "Sam", "telegram:777", "bound"))
    monkeypatch.setattr(correction, "guest_present", lambda: False)
    now = datetime.now(UTC).replace(microsecond=0)
    epoch = int(now.timestamp())
    chat = {"id": 777, "type": "private"}
    receipt = {"date": epoch, "message_id": 20, "chat": chat, "from": {"id": 999, "is_bot": True},
               "photo": [{"file_unique_id": "abc"}], "caption": "Dit is niet de juiste naam."}
    raw = b"\xff\xd8\xff" + b"x" * 800
    ring = CameraSnapshotRingBuffer()
    for payload in (raw, raw + b"other"):
        ring.record_snapshot(CameraSnapshot("camera.test", "image/jpeg", payload, now),
                             source_kind="camera_person_reflex")
    record_camera_photo(ring.directory, "p1", "777", "999", receipt, raw)
    runtime = Mock(_dashboard_owner_principal_id="owner")
    service = InProcessLivingCoreTurnAdapter(runtime, tenant_id="test", installation_id="install")
    engine = Mock()
    monkeypatch.setattr("eva.operations.local_face_enrollment.get_shared_arcface_engine", lambda root: engine)
    face = dict(embedding=[1.] + [0.] * 511, bbox=[1, 1, 101, 100], oppervlak=9900,
                det_score=.9, sharpness=.8, frontal_pose=.9)
    engine.extract_faces.return_value = [face]
    def send(text, *, reply=True, stream=True):
        msg = {"chat": chat, "message_id": 22, "date": epoch, "from": {"id": 777, "is_bot": False},
               "text": text, "reply_to_message": receipt}
        quote = _private_quotation(msg, "999") if reply else None
        if reply:
            assert quote is not None
        message = TelegramInboundMessage(3, "777", 22, 777, now, text, reply_context=quote)
        method = service.respond_stream if stream else service.respond
        result = method(message, principal_id="owner", audience=MemoryAudience.private_person(principal_id="owner"),
                        **({"on_delta": lambda s: None} if stream else {}))
        runtime.respond.assert_not_called()
        assert result.ephemeral
        return result.text
    return send, receipt, engine, face, raw, sender


def test_replied_correction_reassigns_exact_local_profile_and_rechecks_after_reopen(photo, tmp_path):
    send, _, engine, face, raw, _ = photo
    LocalFaceEnrollmentStore(tmp_path).enroll_embedding(person_or_member_id="p1", embedding=face["embedding"])
    for text in ("Nee, dat is Robin!", "Niet Sam maar Robin", "Dat is Sam niet, dat is Robin", "Robin"):
        assert "Robin" in send(text)
        assert engine.extract_faces.call_args.args[0] == raw
        assert LocalFaceEnrollmentStore(tmp_path).match_detections([face])[0]["member_id"] == "p2"
    rows = CameraSnapshotRingBuffer().list_recent()
    assert "Robin" in rows[1]["scene_description"] and not rows[0].get("scene_description")
    assert LocalFaceEnrollmentStore(tmp_path).status_summary()["total_profiles"] == 1
    assert "Sam" in send("Dat ben ik, niet Robin", stream=False)
    assert LocalFaceEnrollmentStore(tmp_path).match_detections([face])[0]["member_id"] == "p1"


def test_replies_never_guess_or_bind_an_invalid_photo(photo, tmp_path):
    send, receipt, engine, face, _, sender = photo
    assert "Beantwoorden" in send("Dat is Robin", reply=False)
    assert "Wie" in send("Dat is niet Robin")
    sender["role"] = "gezin"
    assert "gezinshoofd" in send("Robin")
    sender["role"] = "gezinshoofd"
    receipt["photo"][0]["file_unique_id"] = "different"
    assert "oorspronkelijke" in send("Robin")
    engine.extract_faces.assert_not_called()
    receipt["photo"][0]["file_unique_id"] = "abc"
    engine.extract_faces.return_value = [face, face]
    assert "niets aangepast" in send("Robin")
    assert not (tmp_path / "faces.db").exists()
