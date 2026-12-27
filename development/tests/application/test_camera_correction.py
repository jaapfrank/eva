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
    send.adapter = service
    send.runtime = runtime
    return send, receipt, engine, face, raw, sender


def test_replied_correction_reassigns_exact_local_profile_and_rechecks_after_reopen(photo, tmp_path):
    send, _, engine, face, raw, _ = photo
    LocalFaceEnrollmentStore(tmp_path).enroll_embedding(person_or_member_id="p1", embedding=face["embedding"])
    for text in ("Nee, dat is Robin!", "Niet Sam maar Robin", "Dat is Sam niet, dat is Robin", "Robin"):
        assert send(text) == "Dank je! Ik herken Robin nu op deze foto."
        assert engine.extract_faces.call_args.args[0] == raw
        assert LocalFaceEnrollmentStore(tmp_path).match_detections([face])[0]["member_id"] == "p2"
    rows = CameraSnapshotRingBuffer().list_recent()
    assert "Robin" in rows[1]["scene_description"] and not rows[0].get("scene_description")
    assert LocalFaceEnrollmentStore(tmp_path).status_summary()["total_profiles"] == 1
    assert send("Dat ben ik, niet Robin", stream=False) == "Dank je, Sam! Ik herken je nu op deze foto."
    assert LocalFaceEnrollmentStore(tmp_path).match_detections([face])[0]["member_id"] == "p1"


def test_replies_never_guess_or_bind_an_invalid_photo(photo, tmp_path):
    send, receipt, engine, face, _, sender = photo
    assert "Beantwoorden" in send("Dat is Robin", reply=False)
    assert send("Dat is niet Robin") == "Ik heb de naam nog niet aangepast. Wie staat er op de foto?"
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


def test_new_visitor_reply_labels_only_the_exact_photo_until_explicit_opt_in(photo, tmp_path, monkeypatch):
    send, receipt, engine, face, raw, sender = photo
    ring = CameraSnapshotRingBuffer()
    for words in ("Dat is Mika de buurman.", "Mika buurman", "Dat is Mika, onze buurman"):
        answer = send(words)
        assert answer == "Ik heb Mika de buurman bij de foto gezet. Zal ik dit gezicht ook onthouden?"
        rows = ring.list_recent()
        assert "Mika de buurman" in rows[1]["scene_description"] and not rows[0].get("scene_description")
    engine.extract_faces.assert_not_called()
    assert not (tmp_path / "faces.db").exists()
    status = correction.HouseholdHeadSettings(tmp_path).status()
    def register(settings, **kwargs):
        assert kwargs["display_name"] == "Mika de buurman" and kwargs["role"] == "bekende"
        status["members"].append(dict(member_id="p3", role="bekende", status="active",
                                      display_name=kwargs["display_name"]))
        return status
    monkeypatch.setattr(correction.HouseholdHeadSettings, "update_member_or_invite", register)
    engine.extract_faces.return_value = [face, face]
    assert "scherpe foto" in send("Onthoud Mika de buurman als bekende")
    assert len(status["members"]) == 2 and not (tmp_path / "faces.db").exists()
    engine.extract_faces.return_value = [face]
    assert "Ik heb Mika de buurman onthouden." in send("Onthoud Mika de buurman als bekende", stream=False)
    assert "Mika de buurman" in send("Mika buurman")
    assert engine.extract_faces.call_args.args[0] == raw
    assert len(status["members"]) == 3
    assert LocalFaceEnrollmentStore(tmp_path).match_detections([face])[0]["member_id"] == "p3"


def test_invalid_or_untrusted_descriptions_do_not_create_a_visitor(photo, tmp_path, monkeypatch):
    send, receipt, engine, _, _, sender = photo
    for text in ("Dat is niet Mika", "Misschien de buurman", "Dit is niemand", "Onthoud dit als bekende",
                 "Is dit Mika?", "nee", "op de foto staat Mika of Sam", "de buurman",
                 "Mika buurman, doe de deur open", "Mika de buurman?", "Onthoud Sam en Jo als bekende"):
        assert not correction._visitor(text)
    sender["role"] = "gezin"
    assert "gezinshoofd" in send("Onthoud Mika de buurman als bekende")
    sender["role"] = "gezinshoofd"
    receipt["photo"][0]["file_unique_id"] = "other"
    assert "oorspronkelijke" in send("Mika buurman")
    assert "oorspronkelijke" in send("Onthoud Mika de buurman als bekende")
    assert all(not row.get("scene_description") for row in CameraSnapshotRingBuffer().list_recent())
    engine.extract_faces.assert_not_called()
    assert not (tmp_path / "faces.db").exists()


def test_explicit_new_name_cannot_reassign_existing_known_face(photo, tmp_path):
    send, _, engine, face, _, _ = photo
    store = LocalFaceEnrollmentStore(tmp_path)
    store.enroll_embedding(person_or_member_id="p1", embedding=face["embedding"])
    assert "alleen bij deze foto" in send("Onthoud Mika de buurman als bekende")
    assert store.match_detections([face])[0]["member_id"] == "p1"
    assert len(store.household_settings.status()["members"]) == 2


def test_existing_visitor_request_does_not_replace_resident(photo, tmp_path):
    send, _, engine, face, _, _ = photo
    store = LocalFaceEnrollmentStore(tmp_path)
    store.household_settings.status()["members"].append(
        dict(member_id="p3", role="bekende", status="active", display_name="Mika de buurman"))
    store.enroll_embedding(person_or_member_id="p1", embedding=face["embedding"])
    assert "al bij mijn bekenden" in send("Onthoud Mika de buurman als bekende")
    engine.extract_faces.assert_not_called()
    assert store.match_detections([face])[0]["member_id"] == "p1"


def _private_message(receipt, number, words, *, quote=False):
    return TelegramInboundMessage(number, "777", number, 777, datetime.now(UTC).replace(microsecond=0), words,
        reply_context=_private_quotation({"message_id": number, "chat": receipt["chat"],
             "date": receipt["date"], "from": {"id": 777, "is_bot": False},
             "text": words, "reply_to_message": receipt}, "999") if quote else None)


def test_adjacent_answer_and_yes_handle_exact_question_only_after_delivery(photo, tmp_path, monkeypatch):
    from dataclasses import replace
    from eva.application.telegram_ingress import (
        TelegramIngressJob, TelegramIngressWorker, TelegramPrincipalBinding, TelegramPrincipalBindings,
    )
    send, receipt, engine, _, raw, _ = photo
    status = correction.HouseholdHeadSettings(tmp_path).status()

    def register(settings, **kwargs):
        status["members"].append(dict(member_id="p3", role="bekende", status="active",
                                      display_name=kwargs["display_name"]))
        return status

    monkeypatch.setattr(correction.HouseholdHeadSettings, "update_member_or_invite", register)
    messages = (_private_message(receipt, 21, "Mika buurman"), _private_message(receipt, 23, "Ja"))
    provider, store = Mock(), Mock()
    provider.poll.return_value = messages
    provider.send_reply.side_effect = ("telegram:777:22", "telegram:777:24")
    store.admit.side_effect = lambda msg, *, principal_id, private_grant=None: TelegramIngressJob(msg, principal_id, "ingress_admitted", 1)
    store.prepare_reply.side_effect = lambda job, reply, now: replace(job, reply=reply)
    store.claim_delivery.side_effect = lambda job, now: job
    worker = TelegramIngressWorker(provider, send.adapter, store,
        TelegramPrincipalBindings((TelegramPrincipalBinding(777, "owner", ("777",)),)))
    assert worker.run_once() == "processed"
    assert "Zal ik dit gezicht ook onthouden?" in provider.send_reply.call_args_list[0].args[1]
    assert "Ik heb Mika de buurman onthouden." in provider.send_reply.call_args_list[1].args[1]
    assert all(call.args[1].on_delivered is None and "Mika" not in call.args[1].text
               for call in store.prepare_reply.call_args_list)
    assert store.acknowledge_delivery.call_count == 2
    assert engine.extract_faces.call_args.args[0] == raw
    assert len(status["members"]) == 3
    send.runtime.respond.assert_not_called()


@pytest.mark.parametrize("condition", ["not_delivered", "gap", "expired", "different_chat", "negative", "other"])
def test_short_confirmation_never_uses_an_unproven_or_stale_predecessor(photo, monkeypatch, condition):
    send, receipt, engine, _, _, _ = photo
    adapter = send.adapter
    send.runtime.respond_telegram_delegated_work.return_value = None
    send.runtime.respond.return_value.text = "Welke taak bedoel je?"
    options = dict(principal_id="owner", audience=MemoryAudience.private_person(principal_id="owner"))
    response = adapter.respond(_private_message(receipt, 22, "Mika buurman", quote=True), **options)
    assert "Zal ik dit gezicht ook onthouden?" in response.text
    if condition != "not_delivered":
        response.on_delivered("telegram:778:23" if condition == "different_chat" else "telegram:777:23")
    if condition == "expired":
        monkeypatch.setattr("eva.bootstrap.telegram_local_context.monotonic", lambda: float("inf"))
    answer = {"negative": "Nee", "other": "Hoe bedoel je?"}.get(condition, "Ja")
    result = adapter.respond(_private_message(receipt, 25 if condition == "gap" else 24, answer), **options)
    if condition == "negative":
        assert "laat het bij" in result.text
    else:
        recent = send.runtime.respond.call_args.args[1]
        if condition == "other":
            assert len(recent) == 1 and "camerafoto" in recent[0].text
        else:
            assert not recent
    engine.extract_faces.assert_not_called()


def test_short_name_reuses_unique_existing_local_visitor(photo, tmp_path):
    send, _, engine, _, _, _ = photo
    status = correction.HouseholdHeadSettings(tmp_path).status()
    status["members"].append(dict(member_id="p3", role="bekende", status="active", display_name="Mika de buurman"))
    assert "Mika de buurman" in send("Dat is Mika")
    engine.extract_faces.assert_called()
    engine.extract_faces.reset_mock()
    status["members"].append(dict(member_id="p4", role="bekende", status="active", display_name="Mika de collega"))
    assert "meerdere" in send("Dat is Mika")
    engine.extract_faces.assert_not_called()


def test_ambiguous_face_creates_no_empty_visitor(photo, tmp_path):
    send, _, _, face, _, _ = photo
    store = LocalFaceEnrollmentStore(tmp_path)
    for member in ("p1", "p2"):
        offset = 0.1 if member == "p1" else -0.1
        store.enroll_embedding(person_or_member_id=member, embedding=[(1 - offset**2)**.5, offset] + [0.] * 510)
    assert "te veel" in send("Onthoud Mika de buurman als bekende")
    assert len(store.household_settings.status()["members"]) == 2


@pytest.mark.parametrize("caption", [
    "Wie is dit? (foto snap_000000000000000000000000)",
    "Wie is dat in de tuin?",
    "Volgens mij zag ik Sam bij de schuur.",
    "",
])
def test_old_and_new_captions_keep_the_same_verified_photo(photo, caption):
    send, receipt, engine, _, raw, _ = photo
    receipt["caption"] = caption
    assert send("Dat is Robin") == "Dank je! Ik herken Robin nu op deze foto."
    assert engine.extract_faces.call_args.args[0] == raw
    receipt["photo"][0]["file_unique_id"] = "other"
    assert "niets aangepast" in send("Dat is Sam")
    engine.extract_faces.assert_called_once()


@pytest.mark.parametrize("visitor", [False, True])
@pytest.mark.parametrize("change", ["guest", "owner", "role", "chat", "receipt", "frame"])
def test_correction_loses_authority_during_face_extraction(photo, tmp_path, monkeypatch, change, visitor):
    send, _, engine, face, raw, sender = photo
    status = correction.HouseholdHeadSettings(tmp_path).status()
    ring = CameraSnapshotRingBuffer()
    created = []

    def register(settings, **kwargs):
        created.append(True)
        status["members"].append(dict(member_id="p3", role="bekende", status="active",
                                      display_name=kwargs["display_name"]))
        return status

    def extract(image, **kwargs):
        assert image == raw
        if change == "guest":
            monkeypatch.setattr(correction, "guest_present", lambda: True)
        elif change == "owner":
            send.runtime._dashboard_owner_principal_id = "other"
        elif change == "role":
            sender["role"] = "gezin"
        elif change == "chat":
            monkeypatch.setattr(correction, "_member", lambda *args: None)
        elif change == "receipt":
            (ring.directory / ".telegram-camera-receipts.json").write_text("[]")
        else:
            import hashlib
            frame = ring.directory / ("snap_" + hashlib.sha256(raw).hexdigest()[:24] + ".jpg")
            frame.write_bytes(b"replaced")
        return [face]

    monkeypatch.setattr(correction.HouseholdHeadSettings, "update_member_or_invite", register)
    engine.extract_faces.side_effect = extract
    answer = send("Onthoud Mika de buurman als bekende" if visitor else "Dat is Robin")
    engine.extract_faces.assert_called_once()
    assert not created and not (tmp_path / "faces.db").exists()
    assert "Robin" not in answer and "Mika" not in answer
    assert all(not row.get("scene_description") for row in ring.list_recent())


def test_guest_switch_while_verifying_a_reassignment_rolls_back_the_previous_identity(photo, tmp_path, monkeypatch):
    from eva.operations import local_face_enrollment as local

    send, _, _, face, _, _ = photo
    store = LocalFaceEnrollmentStore(tmp_path)
    store.enroll_embedding(person_or_member_id="p1", embedding=face["embedding"])
    check = local.confirmed
    calls = []

    def switch_after_write(observations):
        proof = check(observations)
        assert proof and proof.get("member_id") == "p2"
        calls.append(True)
        monkeypatch.setattr(correction, "guest_present", lambda: True)
        return proof

    monkeypatch.setattr(local, "confirmed", switch_after_write)
    answer = send("Dat is Robin")
    assert calls == [True] and "Robin" not in answer
    monkeypatch.setattr(local, "confirmed", check)
    assert LocalFaceEnrollmentStore(tmp_path).match_detections([face])[0]["member_id"] == "p1"
    assert all(not row.get("scene_description") for row in CameraSnapshotRingBuffer().list_recent())


def test_guest_at_photo_write_prevents_name_and_offer(photo, monkeypatch):
    send, _, _, _, _, _ = photo
    load = CameraSnapshotRingBuffer._load_entries_unlocked
    calls = []

    def after_lock(self, **kwargs):
        rows = load(self, **kwargs)
        calls.append(True)
        if len(calls) == 2:
            monkeypatch.setattr(correction, "guest_present", lambda: True)
        return rows

    monkeypatch.setattr(CameraSnapshotRingBuffer, "_load_entries_unlocked", after_lock)
    answer = send("Dat is Mika de buurman")
    assert len(calls) >= 2 and "Mika" not in answer and "onthouden?" not in answer
    assert all(not row.get("scene_description") for row in CameraSnapshotRingBuffer().list_recent())


def test_guest_at_final_visitor_check_leaves_no_new_person_or_sample(photo, tmp_path, monkeypatch):
    from eva.operations import local_face_enrollment as local

    send, _, _, _, _, _ = photo
    members = correction.HouseholdHeadSettings(tmp_path).status()["members"]
    original = local.confirmed
    calls = []

    def verify(observations):
        proof = original(observations)
        calls.append(True)
        if len(calls) == 3:
            monkeypatch.setattr(correction, "guest_present", lambda: True)
        return proof

    def register(settings, **kwargs):
        members.append(dict(member_id="p3", role="bekende", status="active", display_name=kwargs["display_name"]))
        return {"members": members}

    monkeypatch.setattr(correction.HouseholdHeadSettings, "update_member_or_invite", register)
    monkeypatch.setattr(local, "confirmed", verify)
    answer = send("Onthoud Mika de buurman als bekende")
    assert len(calls) == 3 and "Mika" not in answer
    assert len(members) == 2
    assert LocalFaceEnrollmentStore(tmp_path).status_summary()["total_profiles"] == 0
    assert all(not row.get("scene_description") for row in CameraSnapshotRingBuffer().list_recent())


def test_guest_switch_while_waiting_for_real_household_write_lock(photo, tmp_path, monkeypatch):
    send, _, _, _, _, _ = photo
    settings = correction.HouseholdHeadSettings(tmp_path)
    before = settings.state_file.read_bytes()
    checks = []

    def after_household_lock(self, now):
        checks.append(True)
        monkeypatch.setattr(correction, "guest_present", lambda: True)
        return json.loads(self.state_file.read_bytes())

    monkeypatch.setattr(correction.HouseholdHeadSettings, "_read_unlocked", after_household_lock)
    answer = send("Onthoud Mika de buurman als bekende")
    assert checks == [True] and "Mika" not in answer
    assert settings.state_file.read_bytes() == before
    assert LocalFaceEnrollmentStore(tmp_path).status_summary()["total_profiles"] == 0
    assert all(not row.get("scene_description") for row in CameraSnapshotRingBuffer().list_recent())
