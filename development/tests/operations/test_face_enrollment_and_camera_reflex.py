"""Tests for float-free enroll_face receipts, Protect high-res capture, and all-camera person reflexes."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
from eva.application.conversation import ConversationActionCall
from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
from eva.operations.doorbell_reflex import DoorbellReflexController
from eva.operations.protect_highres_capture import (
    _match_protect_camera,
    _strip_rtsp_query_and_validate,
    capture_protect_highres_frame,
    image_dimensions,
    resolve_sensor_camera_hint,
)


def _make_jpeg(width: int, height: int) -> bytes:
    """Build minimal valid JPEG bytes (SOI + APP0 + SOF0 + EOI) without requiring Pillow."""
    sof0_payload = b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof0 = b"\xff\xc0" + (len(sof0_payload) + 2).to_bytes(2, "big") + sof0_payload
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9" + (b"\x00" * 600)


def _assert_no_floats(obj: Any) -> None:
    if isinstance(obj, float):
        raise AssertionError(f"Unexpected float in receipt: {obj!r}")
    if isinstance(obj, dict):
        for v in obj.values():
            _assert_no_floats(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _assert_no_floats(v)


def _owner_turn() -> Any:
    return SimpleNamespace(
        conversation_id="telegram:999000111",
        message_id="msg-face-1",
        principal_id="owner-alpha",
        text="Registreer mijn gezicht via de tuincamera",
        audience=SimpleNamespace(kind="private_person", principal_id="owner-alpha"),
    )


def test_enroll_face_receipt_forbids_floats_and_upgrades_lowres_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.operations import local_face_enrollment, protect_highres_capture

    low_jpg = _make_jpeg(640, 360)
    high_jpg = _make_jpeg(1920, 1080)
    enrolled_bytes: list[bytes] = []

    class _FakeStore:
        def enroll_photo(self, *, person_or_member_id: str, image_bytes: bytes, default_role: str = "bekende") -> dict[str, Any]:
            enrolled_bytes.append(image_bytes)
            return {
                "ok": True,
                "member_id": "owner-alpha",
                "display_name": person_or_member_id,
                "role": default_role,
                "samples": 2,
                "quality": 0.6036,  # Raw float that previously crashed ConversationActionReceipt!
                "quality_pct": 60,
                "quality_ppm": 603600,
                "faces_detected": 1,
                "largest_face_area_px": 18400,
                "largest_det_score_pct": 91,
                "cloud_storage": False,
            }

        def inspect_photo_diagnostics(self, image_bytes: bytes) -> dict[str, int]:
            w, h = image_dimensions(image_bytes)
            return {"image_width_px": w, "image_height_px": h, "faces_detected": 0, "largest_face_area_px": 0, "largest_det_score_pct": 0}

    monkeypatch.setattr(local_face_enrollment, "LocalFaceEnrollmentStore", _FakeStore)
    monkeypatch.setattr(
        protect_highres_capture,
        "capture_protect_highres_frame",
        lambda **kwargs: (high_jpg, "image/jpeg", "Garden Cam"),
    )

    runtime = SimpleNamespace(_delegated_work_owner_service=None, _dashboard_owner_principal_id="owner-alpha")
    provider = CameraPhotoConversationActions(
        runtime_loader=lambda: runtime,
        buffer_factory=lambda: CameraSnapshotRingBuffer(tmp_path / "snaps"),
    )
    monkeypatch.setattr(
        provider,
        "_discover_all_cameras",
        lambda: [{"camera_entity_id": "camera.garden_high_2", "label": "Garden Cam High resolution channel", "area_id": "garden"}],
    )
    monkeypatch.setattr(
        provider,
        "_capture_any_camera",
        lambda all_cams, **kw: (CameraSnapshot("camera.garden_high_2", "image/jpeg", low_jpg, datetime.now(UTC)), "Garden Cam High resolution channel"),
    )

    call = ConversationActionCall(
        call_id="call-enroll-1",
        name="send_camera_photo",
        arguments={"operation": "enroll_face", "person_name": "Alex", "person_role": "gezin", "area_or_hint": "garden"},
    )
    receipt = provider.execute(_owner_turn(), call)
    out = receipt.output
    _assert_no_floats(out)
    assert out["status"] == "verified"
    assert out["used_highres_source"] is True
    assert out["image_width_px"] == 1920
    assert out["image_height_px"] == 1080
    assert out["faces_detected"] == 1
    assert out["largest_face_area_px"] == 18400
    assert out["largest_det_score_pct"] == 91
    enrolled = out["enrolled"]
    assert isinstance(enrolled, dict)
    assert enrolled["quality_pct"] == 60
    assert enrolled["quality_ppm"] == 603600
    assert "quality" not in enrolled
    assert enrolled_bytes == [high_jpg]


def test_enroll_face_failure_returns_factual_resolution_and_detection_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.operations import local_face_enrollment, protect_highres_capture

    low_jpg = _make_jpeg(640, 360)

    class _RejectStore:
        def enroll_photo(self, **kwargs: Any) -> dict[str, Any]:
            raise ValueError("Geen scherp gezicht herkend op deze foto")

        def inspect_photo_diagnostics(self, image_bytes: bytes) -> dict[str, int]:
            w, h = image_dimensions(image_bytes)
            return {
                "image_width_px": w,
                "image_height_px": h,
                "faces_detected": 1,
                "largest_face_area_px": 920,
                "largest_det_score_pct": 48,
            }

    monkeypatch.setattr(local_face_enrollment, "LocalFaceEnrollmentStore", _RejectStore)
    monkeypatch.setattr(protect_highres_capture, "capture_protect_highres_frame", lambda **kwargs: None)

    runtime = SimpleNamespace(_delegated_work_owner_service=None, _dashboard_owner_principal_id="owner-alpha")
    provider = CameraPhotoConversationActions(
        runtime_loader=lambda: runtime,
        buffer_factory=lambda: CameraSnapshotRingBuffer(tmp_path / "snaps"),
    )
    cams = [{"camera_entity_id": "camera.garden_high", "label": "Garden Cam", "area_id": "garden"}]
    monkeypatch.setattr(provider, "_discover_all_cameras", lambda: cams)
    monkeypatch.setattr(
        provider,
        "_capture_any_camera",
        lambda all_cams, **kw: (CameraSnapshot("camera.garden_high", "image/jpeg", low_jpg, datetime.now(UTC)), "Garden Cam"),
    )

    call = ConversationActionCall(
        call_id="call-enroll-2",
        name="send_camera_photo",
        arguments={"operation": "enroll_face", "person_name": "Alex", "area_or_hint": "garden"},
    )
    receipt = provider.execute(_owner_turn(), call)
    out = receipt.output
    _assert_no_floats(out)
    assert out["status"] == "unavailable"
    assert out["image_width_px"] == 640
    assert out["image_height_px"] == 360
    assert out["faces_detected"] == 1
    assert out["largest_face_area_px"] == 920
    assert out["largest_det_score_pct"] == 48
    assert out["available_cameras"] == cams


def test_protect_rtsp_validation_and_camera_matching() -> None:
    assert _strip_rtsp_query_and_validate("rtsps://192.0.2.10:7441/token123?enableSrtp", "192.0.2.10") == "rtsps://192.0.2.10:7441/token123"
    # SSRF / empty expected_host / host mismatch / bad port / @ userinfo / scheme / control chars rejection
    assert _strip_rtsp_query_and_validate("rtsps://192.0.2.10:7441/token123", "") is None
    assert _strip_rtsp_query_and_validate("rtsps://198.51.100.9:7441/token123", "192.0.2.10") is None
    assert _strip_rtsp_query_and_validate("http://192.0.2.10/secret", "192.0.2.10") is None
    assert _strip_rtsp_query_and_validate("rtsps://user:pw@192.0.2.10:7441/x", "192.0.2.10") is None
    assert _strip_rtsp_query_and_validate("rtsps://@192.0.2.10:7441/x", "192.0.2.10") is None
    assert _strip_rtsp_query_and_validate("rtsps://192.0.2.10:99999/x", "192.0.2.10") is None
    assert _strip_rtsp_query_and_validate("rtsps://192.0.2.10:7441/x\n-y", "192.0.2.10") is None
    assert _strip_rtsp_query_and_validate("rtsps://192.0.2.10:7441/x y", "192.0.2.10") is None

    cams = [
        {"id": "cam-1", "name": "Garage Door Cam"},
        {"id": "cam-2", "name": "Back Garden Cam"},
    ]
    matched_garden = _match_protect_camera(cams, camera_hint="Back Garden Cam High resolution channel")
    assert matched_garden is not None and matched_garden["id"] == "cam-2"
    matched_garage = _match_protect_camera(cams, camera_hint="Garage Door Cam")
    assert matched_garage is not None and matched_garage["id"] == "cam-1"
    # Ambiguous tie must return None rather than guessing the wrong camera
    assert _match_protect_camera(cams, camera_hint="Cam") is None
    assert resolve_sensor_camera_hint("binary_sensor.cam_yard_person_detected_2", "Back Garden Cam Person detected") == "Back Garden Cam"
    assert resolve_sensor_camera_hint("binary_sensor.cam_yard_person_detected_2", "") == "cam_yard_2"


def test_capture_protect_highres_uses_rtsp_when_fhd_snapshot_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.operations import appliance_mcp_gateway, protect_highres_capture

    high_jpg = _make_jpeg(1920, 1080)
    captured_urls: list[str] = []

    class _FakeHub:
        def __init__(self, rt: Path) -> None:
            _ = rt

        def list_services(self) -> list[dict[str, Any]]:
            return [{"service_id": "unifi_protect_test", "service_kind": "unifi_protect", "has_credential": True}]

        def _load_service_cfg(self, sid: str) -> dict[str, Any]:
            return {"base_url": "https://192.0.2.10", "verify_tls": False}

        def _get_credentials(self, sid: str) -> tuple[str, str]:
            return ("", "test-key")

        def _unifi_headers(self, cfg: dict[str, Any], user: str, secret: str) -> dict[str, str]:
            return {"X-API-KEY": secret}

        def _http_request(self, base_url: str, method: str, path: str, **kw: Any) -> tuple[int, dict[str, str], bytes]:
            if path.endswith("/cameras"):
                body = json.dumps([
                    {"id": "cid-yard", "name": "Back Garden", "featureFlags": {"supportFullHdSnapshot": False}},
                ]).encode()
                return 200, {"content-type": "application/json"}, body
            if path.endswith("/rtsps-stream"):
                body = json.dumps({"high": "rtsps://192.0.2.10:7441/streamtok?enableSrtp", "medium": None}).encode()
                return 200, {"content-type": "application/json"}, body
            return 404, {}, b""

    monkeypatch.setattr(appliance_mcp_gateway, "UniversalIntegrationHub", _FakeHub)
    monkeypatch.setattr(
        protect_highres_capture,
        "_capture_rtsp_frame_ffmpeg",
        lambda url, timeout_s=6.0: (captured_urls.append(url) or high_jpg),
    )
    protect_highres_capture._CAMERAS_CACHE.clear()

    res = capture_protect_highres_frame(camera_hint="Back Garden", runtime_root=tmp_path)
    assert res is not None
    raw, ct, name = res
    assert ct == "image/jpeg" and name == "Back Garden" and raw == high_jpg
    assert captured_urls == ["rtsps://192.0.2.10:7441/streamtok"]


def test_doorbell_reflex_extends_to_all_camera_person_sensors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.operations import doorbell_reflex

    assert DoorbellReflexController.classify_trigger_entity("binary_sensor.g4_doorbell_person_detected") == "person"
    assert DoorbellReflexController.classify_trigger_entity("binary_sensor.yard_cam_person_detected") == "camera_person"
    assert DoorbellReflexController.classify_trigger_entity("binary_sensor.yard_cam_person_detected_2") == "camera_person"
    assert DoorbellReflexController.classify_trigger_entity("binary_sensor.home_person_occupancy") is None
    assert DoorbellReflexController.classify_trigger_entity("sensor.yard_cam_person_detected") is None

    ha_states = [
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "camera.yard_cam_low_resolution_channel", "state": "recording", "attributes": {"friendly_name": "Yard Low"}},
        {"entity_id": "camera.yard_cam_high_resolution_channel", "state": "recording", "attributes": {"friendly_name": "Garage Cam High resolution channel"}},
        {"entity_id": "camera.yard_cam_high_resolution_channel_2", "state": "recording", "attributes": {"friendly_name": "Garden Cam High resolution channel"}},
    ]
    monkeypatch.setattr(doorbell_reflex, "ha_list_all_states", lambda url, tok: ha_states)

    high_jpg = _make_jpeg(1920, 1080)
    captured_cams: list[tuple[str, str]] = []

    class _FakeFaceStore:
        def __init__(self, faces: list[dict[str, Any]]) -> None:
            self._faces = faces

        def analyze_image_bytes(self, raw: bytes) -> dict[str, Any]:
            return {"models_ready": True, "faces": list(self._faces)}

    class _FakeBio:
        def __init__(self) -> None:
            self.observed: list[tuple[str, str]] = []

        def observe_camera_frame(self, *, source_id: str, room_id: str, faces: list[Any]) -> None:
            self.observed.append((source_id, room_id))

    bio = _FakeBio()
    ctrl = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=tmp_path / "mp",
        face_store=_FakeFaceStore([{"status": "known_candidate", "person_label": "Alex", "role": "gezinshoofd", "member_id": "owner-alex", "similarity_ppm": 760000}]),  # type: ignore[arg-type]
        biometrics=bio,  # type: ignore[arg-type]
        highres_capturer=lambda *, camera_hint, camera_entity_id, runtime_root=None: (
            captured_cams.append((camera_hint, camera_entity_id)) or (high_jpg, "image/jpeg", camera_hint)
        ),
    )

    r1 = ctrl.handle_camera_person_trigger(
        entity_id="binary_sensor.yard_cam_person_detected_2",
        friendly_name="Garden Cam Person detected",
    )
    assert r1["status"] == "camera_resident_recognized"
    assert r1["person"] == "Alex"
    assert r1["camera"] == "Garden Cam"
    assert captured_cams == [("Garden Cam", "camera.yard_cam_high_resolution_channel_2")]
    assert bio.observed == [("camera.yard_cam_high_resolution_channel_2", "Garden Cam")]

    # Second immediate trigger on same sensor is debounced (no spam)
    r2 = ctrl.handle_camera_person_trigger(
        entity_id="binary_sensor.yard_cam_person_detected_2",
        friendly_name="Garden Cam Person detected",
    )
    assert r2["status"] == "debounced"

    # Unknown person while someone is home -> quiet observation (zero spam)
    ctrl_quiet = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=tmp_path / "mp2",
        face_store=_FakeFaceStore([{"status": "unknown", "bbox": [1, 2, 3, 4]}]),  # type: ignore[arg-type]
        biometrics=_FakeBio(),  # type: ignore[arg-type]
        highres_capturer=lambda **kw: (high_jpg, "image/jpeg", "Garage Cam"),
    )
    r_quiet = ctrl_quiet.handle_camera_person_trigger(
        entity_id="binary_sensor.yard_cam_person_detected",
        friendly_name="Garage Cam Person detected",
    )
    assert r_quiet["status"] == "camera_quiet_person_observed"
    assert r_quiet["someone_home"] is True


def test_discover_configured_cameras_skips_low_resolution_entities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.adapters.connectors import camera_snapshot_buffer as csb

    tok_file = tmp_path / "ha.token"
    tok_file.write_text("ha-test-tok", encoding="utf-8")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", "http://ha.local:8123")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_TOKEN_FILE", str(tok_file))

    class _FakeDiscovery:
        def __init__(self, *, base_url: str, token: str) -> None:
            _ = (base_url, token)

        def discover(self) -> Any:
            return SimpleNamespace(
                devices=(
                    SimpleNamespace(camera_entity_id="camera.yard_low_resolution_channel", area_id="", integration="unifiprotect"),
                    SimpleNamespace(camera_entity_id="camera.yard_high_resolution_channel", area_id="yard", integration="unifiprotect"),
                )
            )

    monkeypatch.setattr(csb, "HomeAssistantCameraDiscovery", _FakeDiscovery)
    monkeypatch.setattr(csb, "_fetch_ha_state_cameras", lambda b, t: {"camera.yard_high_resolution_channel": "Yard High"})
    cams = csb.discover_configured_cameras()
    eids = [c["camera_entity_id"] for c in cams]
    assert eids == ["camera.yard_high_resolution_channel"]


def test_outdoor_camera_unknown_face_never_triggers_indoor_privacy_shield_and_protect_timeout_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.application.biometric_presence import BiometricPresenceFusion
    from eva.application.household_head_settings import HouseholdHeadSettings
    from eva.operations import doorbell_reflex

    mp_dir = tmp_path / "mp"
    hh = HouseholdHeadSettings(mp_dir)
    bio = BiometricPresenceFusion(mp_dir, hh)
    assert bio.is_privacy_shield_active()[0] is False

    ha_states = [
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "camera.yard_high_resolution_channel", "state": "recording", "attributes": {"friendly_name": "Yard Cam High resolution channel"}},
    ]
    monkeypatch.setattr(doorbell_reflex, "ha_list_all_states", lambda url, tok: ha_states)

    ha_fallback_jpg = _make_jpeg(640, 360)
    fallback_calls: list[str] = []

    class _UnknownFaceStore:
        def analyze_image_bytes(self, raw: bytes) -> dict[str, Any]:
            return {
                "models_ready": True,
                "faces": [{"status": "unknown", "bbox": [10, 10, 80, 80], "det_score": 0.92, "oppervlak": 4900}],
            }

    def _timeout_protect(**kwargs: Any) -> None:
        raise TimeoutError("Protect controller timed out")

    ctrl = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=mp_dir,
        face_store=_UnknownFaceStore(),  # type: ignore[arg-type]
        biometrics=bio,
        highres_capturer=_timeout_protect,
        snapshot_capturer=lambda *, camera_entity_id=None, area_or_hint=None: (
            fallback_calls.append(str(camera_entity_id))
            or (CameraSnapshot(str(camera_entity_id), "image/jpeg", ha_fallback_jpg, datetime.now(UTC)), "Yard Cam")
        ),
    )
    res = ctrl.handle_camera_person_trigger(
        entity_id="binary_sensor.yard_person_detected",
        friendly_name="Yard Cam Person detected",
    )
    assert res["status"] == "camera_quiet_person_observed"
    assert fallback_calls == ["camera.yard_high_resolution_channel"]
    # Crucial: an outdoor passerby must NEVER activate the indoor bystander privacy shield!
    assert bio.is_privacy_shield_active()[0] is False
    # Dutch doorbell person entity stays classified as doorbell "person"
    assert DoorbellReflexController.is_doorbell_trigger_entity("binary_sensor.voordeur_persoon_gedetecteerd") == "person"
