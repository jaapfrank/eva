"""Wire compatibility, privacy boundaries and scope of live camera work."""
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application import cast_v2_protocol as cast
from eva.application.biometric_presence import BiometricPresenceFusion


def test_cast_heartbeat_and_launch_over_fragmented_frames():
    def message(ns, **payload):
        return cast.encode_cast_v2_frame(source_id="receiver-0", destination_id="sender-0", namespace=ns, payload=payload)

    incoming = bytearray(
        message(cast.NS_HEARTBEAT, type="PING")
        + message(cast.NS_RECEIVER, type="RECEIVER_STATUS", status={})
        + message(cast.NS_RECEIVER, type="RECEIVER_STATUS", status={
            "applications": [{"appId": "CC1AD845", "transportId": "session-1", "displayName": "Schérm"}],
            "volume": {"level": 0.334, "muted": False},
        })
    )
    sent = []

    def recv(n):
        size = min(n, 3)
        chunk = bytes(incoming[:size])
        del incoming[:size]
        return chunk

    sock = SimpleNamespace(settimeout=lambda _: None, recv=recv, sendall=sent.append)
    result = cast._native.cast_session(sock, monotonic() + 10, {}, "room", "CC1AD845",
                                       "https://example.test/internal/v1/dashboard/holostage")
    assert result["launched"] and result["volume_level"] == 0.33
    assert result["active_applications"] == [{"app_id": "CC1AD845", "display_name": "Schérm"}]
    messages = [cast.decode_cast_v2_body(data[4:]) for data in sent]
    assert [m["payload"]["type"] for m in messages] == ["CONNECT", "GET_STATUS", "PONG", "LAUNCH", "CONNECT", "LOAD"]
    assert messages[-1]["destination_id"] == "session-1"


def test_invalid_cast_lengths_and_query_credentials():
    for body in (b"\x80", b"\x12\x10tiny", b"\x80" * 11, b"\x07", b"x" * 65537):
        with pytest.raises(ValueError):
            cast.decode_cast_v2_body(body)
    with pytest.raises(ValueError):
        cast.validate_stage_cast_url("https://example.test/internal/v1/dashboard/holostage?%74oken=secret")


def test_ambiguous_face_never_picks_first_member(tmp_path):
    people = [{"member_id": name, "display_name": name, "status": "active", "role": "gezin"}
              for name in ("Sam Vis", "Sam Vos")]
    household = Mock()
    household.status.return_value = {"members": people}
    fusion = BiometricPresenceFusion(tmp_path, household)
    fusion.speaker.status_summary = lambda **kwargs: {}
    now = datetime.now(UTC)
    face = {"bbox": (40, 40, 130, 130), "status": "known_candidate", "person_label": "Sam",
            "similarity_ppm": 710000, "margin_ppm": 130000}
    result = fusion.observe_camera_frame(source_id="camera.entry", faces=[face, dict(face, bbox=(180, 40, 270, 130))], now=now)
    household.status.assert_called_once_with(now=now)
    assert result["privacy_shield_active"] and result["household_candidate"] is None
    assert fusion.snapshot(now=now + timedelta(seconds=31))["active_tracklets"] == 0



def test_vision_stream_preserves_split_text_and_real_usage():
    from eva.adapters.local_tokenizer import native_text
    from eva.adapters.model.holostage_vision import HoloStageVisionError

    events = (
        b'data: {"type":"response.output_text.delta","delta":"two  words"}\r\n'
        b'data: {"type":"response.completed","response":{"usage":{"input_tokens":11,"output_tokens":3,"total_tokens":14}}}'
    )
    chunks = (events[i:i + 3] for i in range(0, len(events), 3))
    assert native_text().vision_read(chunks, len(events), HoloStageVisionError) == ("two words", 11, 3, 14)
    with pytest.raises(HoloStageVisionError) as error:
        native_text().vision_read([events], len(events) - 1, HoloStageVisionError)
    assert error.value.category == "response_too_large"


def test_photo_label_does_not_imply_enrollment_or_select_ambiguous_names():
    from eva.adapters.local_tokenizer import native_text

    native = native_text()
    assert native.camera_visitor("Dit is Jan, mijn buurman") == ("Jan de buurman", False)
    assert native.camera_visitor("Onthoud Jan als bekende") == ("Jan", True)
    assert native.camera_visitor("Dit is Niemand") is None
    people = [{"role": "bekende", "display_name": label, "status": "active"}
              for label in ("Jan de buurman", "Jan de collega")]
    assert native.camera_known("Jan", False, False, people) is None
    assert native.camera_target("Dat was Jan de collega", people, {}) == people[1]
    assert native.camera_target("Dat was Jan de collega?", people, {}) is None


def test_private_candidate_metadata_cannot_cross_the_face_bridge():
    from eva.adapters.connectors.local_face_identity import CONTRACT, EVIDENCE_KIND, validate_face_observation

    face = {"region": [1, 2, 20, 30], "status": "unknown"}
    payload = {
        "contract": CONTRACT, "backend": "arcface", "profile_revision": "a" * 64,
        "backend_revision": "test", "image_sha256": "b" * 64, "evidence_kind": EVIDENCE_KIND,
        "analyzed_at": datetime.now(UTC).isoformat(), "faces": [face],
    }
    assert validate_face_observation(payload, "b" * 64, "test") is payload
    face["similarity_ppm"] = 123
    with pytest.raises(ValueError):
        validate_face_observation(payload, "b" * 64, "test")
