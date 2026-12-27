"""Offline installed-route check. Pipe to the service interpreter with python -B -."""
from datetime import UTC, datetime
import hashlib
import json
from itertools import count
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


def check(ok, step):
    if not ok:
        raise RuntimeError(f"Camera reflex check failed: {step}")


def exercise(root: Path):
    from eva.adapters.connectors.telegram import _private_quotation
    from eva.adapters.connectors.telegram_session import _EvaAiogramSession
    from eva.operations import doorbell_reflex as reflex
    from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore
    from eva.bootstrap import camera_correction
    from eva.operations.camera_photo_receipts import lookup_camera_photo

    member = dict(member_id="resident", display_name="Testbewoner", role="gezinshoofd",
                  status="active", telegram_user_id=777)
    visitor = dict(member_id="visitor", display_name="Proefbezoeker", role="bekende", status="active")
    state = root / "household-head-state.json"
    state.write_text(json.dumps({"contract": "EvaHouseholdHeadState/v1", "eva_profile": {}, "members": [member, visitor]}))
    state.chmod(0o600)
    chat = {"id": 777, "type": "private"}
    sent = []
    observed = []

    async def transport(self, bot, method, payload, **kw):
        receipt = {"message_id": 41, "date": int(datetime.now(UTC).timestamp()), "chat": chat,
                "from": {"id": 999999, "is_bot": True}, "photo": [{"file_unique_id": "test-photo"}]}
        sent.append((method, payload, kw.get("photo"), receipt))
        return receipt

    captures = count(1)

    def capture(**kw):
        return b"\xff\xd8\xff" + bytes([next(captures)]) * 400, "application/octet-stream", "Proefcamera"

    engine = Mock()
    states = [{"entity_id": "person.fixture", "state": "home"}]
    with (patch.object(reflex, "ha_list_all_states", return_value=states),
          patch("eva.operations.local_face_enrollment.get_shared_arcface_engine", return_value=engine),
          patch.object(_EvaAiogramSession, "call_raw", transport)):
        controller = reflex.DoorbellReflexController(
            ha_url="https://invalid.invalid", ha_token="synthetic", mp_dir=root,
            telegram_bot_token="999999:synthetic", highres_capturer=capture, snapshot_capturer=Mock())
        store = controller.face_store
        store.enroll_embedding(person_or_member_id="visitor", embedding=[1.] + [0.] * 511)
        analyze = store.analyze_image_bytes_with_embeddings

        def observe(raw):
            result = analyze(raw)
            observed.append(result["faces"][0]["similarity_ppm"])
            return result

        def trigger(score, camera):
            def extract(raw, *args, **kwargs):
                # Vary the viewing angle per shutter while keeping each similarity exact.
                angle = 0.0 if camera == "duplicate" else raw[3] * .25
                spread = math.sqrt(1 - score**2)
                vector = [score, spread * math.cos(angle), spread * math.sin(angle)] + [0.] * 509
                return [dict(embedding=vector, bbox=[1, 1, 101, 101], oppervlak=10000,
                             sharpness=.8, det_score=.9, frontal_pose=.9)]

            engine.extract_faces.side_effect = extract
            with patch.object(store, "analyze_image_bytes_with_embeddings", observe):
                return controller.handle_camera_person_trigger(
                    entity_id="binary_sensor." + camera, burst_offsets=(.001, .002))

        weak = trigger(.38, "fixture_a_person")
        check(observed == [380000] * 3 and not sent, "three weak frames must stay local")
        ring = reflex.CameraSnapshotRingBuffer(root / "camera-snapshots")
        check(weak["status"] == "camera_quiet_person_observed" and "person" not in weak
              and not (root / "proactive-inbox.json").exists()
              and not ring.list_recent()[0]["scene_description"], "weak match must not name a visitor")
        duplicate = trigger(.75, "duplicate")
        check(duplicate["status"] == "camera_quiet_person_observed" and not sent,
              "repeated identical vectors must stay local")
        strong = trigger(.75, "fixture_b_person")
        check(observed == [380000] * 3 + [750000] * 6 and strong.get("person") == visitor["display_name"]
              and strong.get("telegram_sent") == len(sent) == 1, "one delivery per clear burst")
        method, payload, photo, receipt = sent[0]
        check(method == "sendPhoto" and payload["chat_id"] == "777"
              and visitor["display_name"] in payload["caption"], "private recipient and caption")
        number = receipt["message_id"]
        reply = _private_quotation({"message_id": number + 1, "date": receipt["date"], "chat": chat,
                                    "from": {"id": 777, "is_bot": False}, "text": "Test",
                                    "reply_to_message": receipt}, "999999")
        if reply is None or reply.source_ref != "telegram:777:41":
            raise RuntimeError("Missing camera reply")
        found = lookup_camera_photo(reply.source_ref, marker=reply.text, member_id="resident",
                                    occurred_at=reply.occurred_at)
        check(found == "snap_" + hashlib.sha256(photo[1]).hexdigest()[:24], "exact delivered frame")

        sender = next(m for m in controller.hh.status()["members"] if m["member_id"] == "resident")
        owner = sender["principal_id"]
        turn = Mock(project_id=None, conversation_id="telegram:777", text="Dat ben ik",
                    principal_id=owner, reply_context=reply)
        turn.audience.kind = "private_person"
        runtime = Mock(_dashboard_owner_principal_id=owner)
        reader = runtime.private_person_memory_sources.return_value
        reader._owner, reader._binding = owner, sender["principal_binding_id"]
        reader._private_channels.return_value = True
        reader._bindings.private_bridge_principal.return_value = turn.conversation_id
        with patch.object(camera_correction, "guest_present", return_value=False):
            result = camera_correction.correction(runtime, turn)
        check(result and "Testbewoner" in result, "owner correction")
        check(engine.extract_faces.call_args.args[0] == photo[1], "rechecked delivered bytes")
        faces = LocalFaceEnrollmentStore(root).analyze_image_bytes(photo[1])["faces"]
        check(faces[0].get("member_id") == "resident", "corrected match after reopen")


def main():
    blocked = Mock(side_effect=RuntimeError("Network disabled"))
    with (TemporaryDirectory() as tmp,
          patch.dict(os.environ, {"EVA_MODEL_PROVIDER_DIRECTORY": tmp, "EVA_DATA_DIR": tmp, "HOME": tmp}, clear=True),
          patch("socket.getaddrinfo", blocked), patch("socket.socket.connect", blocked),
          patch("socket.socket.connect_ex", blocked), patch("socket.socket.sendto", blocked)):
        exercise(Path(tmp))
        check(not blocked.called, "unexpected network attempt")
    print("OK: weak and duplicate frames quiet, 3 distinct strong frames, 1 simulated delivery, reply binding and corrected profile, offline")


if __name__ == "__main__":
    main()
