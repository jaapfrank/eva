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

    for source in [("unifi_protect_test", "cid-other"), ("other_controller", "cid-yard")]:
        assert capture_protect_highres_frame(camera_hint="Back Garden", runtime_root=tmp_path,
                                             required_source=source) is None
    assert captured_urls == []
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
        face_store=_FakeFaceStore([{"status": "known_candidate", "person_label": "Alex", "role": "gezinshoofd", "member_id": "owner-alex", "similarity_ppm": 760000, "margin_ppm": 200000, "bbox": [20, 20, 120, 140], "det_score": .9, "sharpness": .8, "frontal_pose": .8}]),  # type: ignore[arg-type]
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

        def discover(self, *, labels) -> Any:
            labels["camera.yard_high_resolution_channel"] = "Yard High"
            return SimpleNamespace(
                devices=(
                    SimpleNamespace(camera_entity_id="camera.yard_low_resolution_channel", area_id="", integration="unifiprotect"),
                    SimpleNamespace(camera_entity_id="camera.yard_high_resolution_channel", area_id="yard", integration="unifiprotect"),
                )
            )

    monkeypatch.setattr(csb, "HomeAssistantCameraDiscovery", _FakeDiscovery)
    monkeypatch.setattr(csb, "_fetch_ha_state_cameras", lambda *_: pytest.fail("duplicate state request"))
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


def test_inspect_camera_and_all_cameras_upgrade_highres_run_arcface_and_guard_vision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.operations import local_face_enrollment, protect_highres_capture

    low_jpg = _make_jpeg(640, 360)
    # Build >1.1 MB high-res JPEG to prove ArcFace receives full bytes while vision receives capped bytes.
    big_high_jpg = _make_jpeg(3840, 2160) + (b"\x00" * 1_200_000)
    capped_jpg = _make_jpeg(1920, 1080)
    face_seen_sizes: list[int] = []
    vision_calls: list[tuple[int, str]] = []
    protect_calls: list[tuple[str, str]] = []

    class _FakeStore:
        def analyze_image_bytes(self, image_bytes: bytes) -> dict[str, Any]:
            face_seen_sizes.append(len(image_bytes))
            if len(image_bytes) == len(big_high_jpg):
                return {
                    "models_ready": True,
                    "faces": [
                        {
                            "status": "known_candidate",
                            "person_label": "Alex",
                            "similarity_ppm": 514000,
                            "margin_ppm": 1000000,
                            "bbox": [100, 100, 260, 300], "role": "gezin", "member_id": "owner-alex",
                            "det_score": .9, "sharpness": .8, "frontal_pose": .8,
                        }
                    ],
                }
            return {"models_ready": True, "faces": []}

    class _FakeVision:
        def analyze_frame(self, data: bytes, *, media_type: str = "image/jpeg", focus_hint: str | None = None) -> Any:
            vision_calls.append((len(data), str(focus_hint or "")))
            return SimpleNamespace(summary_nl="Eén persoon in een jas staat op de oprit.")

    monkeypatch.setattr(local_face_enrollment, "LocalFaceEnrollmentStore", _FakeStore)
    monkeypatch.setattr(
        protect_highres_capture,
        "capture_protect_highres_frame",
        lambda **kwargs: (
            protect_calls.append((str(kwargs.get("camera_hint") or ""), str(kwargs.get("camera_entity_id") or "")))
            or (big_high_jpg, "image/jpeg", "Garage Cam")
        ),
    )
    monkeypatch.setattr(
        protect_highres_capture,
        "fit_jpeg_within_limit",
        lambda raw, max_bytes=1_100_000: capped_jpg,
    )

    buf = CameraSnapshotRingBuffer(tmp_path / "snaps")
    runtime = SimpleNamespace(
        _delegated_work_owner_service=None,
        _dashboard_owner_principal_id="owner-alpha",
    )
    provider = CameraPhotoConversationActions(runtime_loader=lambda: runtime, buffer_factory=lambda: buf)
    monkeypatch.setattr(provider, "_vision_bridge", lambda _rt: _FakeVision())
    cams = [
        {"camera_entity_id": "camera.garage_high", "label": "Garage Cam High resolution channel", "area_id": "garage"},
        {"camera_entity_id": "camera.doorbell_package_camera", "label": "Doorbell Package Camera", "area_id": "door"},
    ]
    monkeypatch.setattr(provider, "_discover_all_cameras", lambda: cams)
    monkeypatch.setattr(
        provider,
        "_capture_any_camera",
        lambda all_cams, camera_entity_id=None, area_or_hint=None: (
            CameraSnapshot(camera_entity_id or "camera.garage_high", "image/jpeg", low_jpg, datetime.now(UTC)),
            "Doorbell Package Camera" if "package" in str(camera_entity_id or "") else "Garage Cam High resolution channel",
        ),
    )

    # 1. inspect_camera upgrades to 4K, feeds full 4K bytes to ArcFace, caps bytes to vision, guards focus_hint
    r_single = provider.execute(
        _owner_turn(),
        ConversationActionCall(
            "call-insp-1",
            "send_camera_photo",
            {"operation": "inspect_camera", "area_or_hint": "garage", "prompt": "Herken je mij?"},
        ),
    )
    out_single: Any = r_single.output
    _assert_no_floats(out_single)
    assert out_single["status"] == "verified"
    obs: Any = out_single["observations"][0]
    assert obs["used_highres_source"] is True
    assert obs["image_width_px"] == 3840 and obs["image_height_px"] == 2160
    assert obs["recognized_people"] == ["Alex"]
    assert obs["face_matches"] == [{"person": "Alex", "similarity_pct": 51, "similarity_ppm": 514000}]
    assert obs["faces_detected"] == 1 and obs["unknown_faces"] == 0
    assert face_seen_sizes == [len(big_high_jpg)]
    assert vision_calls[0][0] == len(capped_jpg)
    assert "lokale gezichtsherkenning" in vision_calls[0][1]
    recent = buf.list_recent(limit=2)
    assert recent and "[Lokaal herkend via gezichtsherkenning: Alex (51%)]" in recent[0]["scene_description"]

    # 2. inspect_all_cameras upgrades main camera + runs ArcFace, while skipping Protect upgrade on package_camera
    protect_calls.clear()
    r_all = provider.execute(
        _owner_turn(),
        ConversationActionCall("call-insp-all", "send_camera_photo", {"operation": "inspect_all_cameras"}),
    )
    out_all: Any = r_all.output
    _assert_no_floats(out_all)
    assert out_all["status"] == "verified"
    by_eid: dict[str, Any] = {str(o["camera_entity_id"]): o for o in out_all["observations"]}
    assert by_eid["camera.garage_high"]["recognized_people"] == ["Alex"]
    assert by_eid["camera.garage_high"]["used_highres_source"] is True
    assert by_eid["camera.doorbell_package_camera"]["used_highres_source"] is False
    assert all("package" not in eid for _, eid in protect_calls)


def test_package_camera_never_matches_main_protect_camera_and_discovery_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.bootstrap import camera_photo_runtime as cpr
    from eva.operations import appliance_mcp_gateway

    protect_cams = [
        {"id": "cam-db", "name": "G4 Doorbell Pro PoE"},
        {"id": "cam-g5", "name": "G5 tuin"},
    ]
    assert (
        _match_protect_camera(
            protect_cams,
            camera_hint="G4 Doorbell Pro PoE Package Camera",
            camera_entity_id="camera.g4_doorbell_pro_poe_package_camera",
        )
        is None
    )
    main_db = _match_protect_camera(
        protect_cams,
        camera_hint="G4 Doorbell Pro PoE High resolution channel",
        camera_entity_id="camera.g4_doorbell_pro_poe_high_resolution_channel",
    )
    assert main_db is not None and main_db["id"] == "cam-db"

    class _FakeHub:
        def __init__(self, rt: Path) -> None:
            _ = rt

        def list_services(self) -> list[dict[str, Any]]:
            return [{"service_id": "unifi_protect", "service_kind": "unifi_protect", "has_credential": True}]

        def execute_service(self, sid: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
            return {"cameras": protect_cams}

    monkeypatch.setattr(appliance_mcp_gateway, "UniversalIntegrationHub", _FakeHub)
    monkeypatch.setattr(
        cpr,
        "discover_configured_cameras",
        lambda: [
            {"camera_entity_id": "camera.g5_high_2", "label": "G5 tuin High resolution channel", "area_id": ""},
            {"camera_entity_id": "camera.g4_db_high", "label": "G4 Doorbell Pro PoE High resolution channel", "area_id": ""},
        ],
    )
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "work" / "model-providers"))
    (tmp_path / "work" / "model-providers").mkdir(parents=True, exist_ok=True)
    provider = CameraPhotoConversationActions(lambda: None)
    discovered = provider._discover_all_cameras()
    # Neither Protect camera should be appended as a duplicate when HA already exposes the High resolution channel.
    assert [c["camera_entity_id"] for c in discovered] == ["camera.g5_high_2", "camera.g4_db_high"]


def test_camera_person_reflex_followup_retry_recognizes_resident_and_doorbell_upgrades_highres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.operations import doorbell_reflex

    ha_states = [
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "camera.yard_high", "state": "recording", "attributes": {"friendly_name": "Yard Cam High resolution channel"}},
        {"entity_id": "camera.doorbell_high", "state": "recording", "attributes": {"friendly_name": "Doorbell High resolution channel"}},
        {"entity_id": "media_player.doorbell_speaker", "state": "idle", "attributes": {}},
    ]
    monkeypatch.setattr(doorbell_reflex, "ha_list_all_states", lambda url, tok: ha_states)

    low_jpg = _make_jpeg(640, 360)
    high_jpg_1 = _make_jpeg(3840, 2160)
    high_jpg_2 = _make_jpeg(3840, 2160) + b"\x00"

    grab_n = {"n": 0}

    def _two_frame_hr(**kw: Any) -> tuple[bytes, str, str]:
        grab_n["n"] += 1
        return (high_jpg_1 if grab_n["n"] == 1 else high_jpg_2), "image/jpeg", "Yard Cam"

    class _SecondFrameFaceStore:
        def analyze_image_bytes_with_embeddings(self, raw: bytes) -> dict[str, Any]:
            second = raw == high_jpg_2
            return {"models_ready": True, "faces": [{
                "status": "known_candidate", "person_label": "Alex", "role": "gezinshoofd",
                "member_id": "owner-alex", "similarity_ppm": 620000 if second else 380000,
                "bbox": [20, 20, 120, 140], "det_score": .9, "margin_ppm": 150000,
                "sharpness": .85 if second else .55, "frontal_pose": .8,
                "_embedding": [1., .5 if second else .1] + [0.] * 510,
            }]}

    class _NoopBio:
        def observe_camera_frame(self, **kw: Any) -> None:
            return None

    mp_dir = tmp_path / "mp"
    ctrl = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=mp_dir,
        face_store=_SecondFrameFaceStore(),  # type: ignore[arg-type]
        biometrics=_NoopBio(),  # type: ignore[arg-type]
        highres_capturer=_two_frame_hr,
    )
    res = ctrl.handle_camera_person_trigger(
        entity_id="binary_sensor.yard_person_detected",
        friendly_name="Yard Cam Person detected",
        followup_retry_delay_s=0.01,
    )
    assert res["status"] == "camera_resident_recognized"
    assert res["person"] == "Alex"
    assert grab_n["n"] == 2
    snaps = CameraSnapshotRingBuffer(mp_dir / "camera-snapshots").list_recent(limit=2)
    assert snaps and "Lokaal herkend via gezichtsherkenning: Alex (62%)." in snaps[0]["scene_description"]

    # Doorbell handle_trigger also upgrades <1280x720 HA thumbnails to high-res before ArcFace
    seen_doorbell_bytes: list[bytes] = []

    class _DoorbellFaceStore:
        def analyze_image_bytes(self, raw: bytes) -> dict[str, Any]:
            seen_doorbell_bytes.append(raw)
            return {
                "models_ready": True,
                "faces": [
                    {
                        "status": "known_candidate",
                        "person_label": "Alex",
                        "role": "gezinshoofd",
                        "member_id": "owner-alex",
                        "similarity_ppm": 710000, "margin_ppm": 160000,
                        "bbox": [20, 20, 120, 140], "det_score": .9, "sharpness": .8, "frontal_pose": .8,
                    }
                ],
            }

    ctrl_db = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=tmp_path / "mp_db",
        face_store=_DoorbellFaceStore(),  # type: ignore[arg-type]
        biometrics=_NoopBio(),  # type: ignore[arg-type]
        snapshot_capturer=lambda **kw: (CameraSnapshot("camera.doorbell_high", "image/jpeg", low_jpg, datetime.now(UTC)), "Doorbell"),
        highres_capturer=lambda **kw: (high_jpg_2, "image/jpeg", "Doorbell"),
        tts_synthesizer=lambda txt: None,
    )
    monkeypatch.setattr(ctrl_db, "speak_on_doorbell", lambda *a, **kw: True)
    r_db = ctrl_db.handle_trigger("ring")
    assert r_db["status"] == "resident_welcomed"
    assert seen_doorbell_bytes == [high_jpg_2]


def test_arcface_highres_tiled_fallback_and_native_crop_refinement() -> None:
    import io
    np: Any = pytest.importorskip("numpy")
    pil_image: Any = pytest.importorskip("PIL.Image")
    from eva.operations.local_arcface_onnx import LocalArcFaceEngine

    eng = object.__new__(LocalArcFaceEngine)
    eng._infer_lock = __import__("threading").Lock()
    eng._rec_in = "in"

    class _FakeRec:
        def run(self, _outs: Any, _feed: dict[str, Any]) -> list[Any]:
            vec = np.zeros((1, 512), dtype=np.float32)
            vec[0, 0] = 1.0
            return [vec]

    eng._rec = _FakeRec()  # type: ignore[assignment]
    calls: list[tuple[int, int]] = []

    def _fake_detect(pil_rgb: Any, *, det_thresh: float, max_faces: int, np: Any, image_cls: Any) -> list[Any]:
        w, h = pil_rgb.size
        calls.append((w, h))
        # Global 1920x1080 returns 0 faces; tile returns 1 face; native refinement crop returns sharper landmarks
        if (w, h) == (1920, 1080):
            return []
        if len(calls) == 2:
            bx = np.array([100.0, 120.0, 220.0, 260.0], dtype=np.float32)
            kp = np.array([[135.0, 165.0], [185.0, 165.0], [160.0, 195.0], [140.0, 225.0], [180.0, 225.0]], dtype=np.float32)
            return [(0.75, bx, kp)]
        if w == 700 and h == 700:
            # Native refinement window: side = max(640, 140 * 5.0) = 700 centered near (160, 190) -> cropped at (0, 0, 700, 700)
            bx = np.array([102.0, 122.0, 218.0, 258.0], dtype=np.float32)
            kp = np.array([[136.0, 166.0], [184.0, 166.0], [160.0, 194.0], [141.0, 224.0], [179.0, 224.0]], dtype=np.float32)
            return [(0.91, bx, kp)]
        return []

    eng._detect_on_pil = _fake_detect  # type: ignore[method-assign]
    buf = io.BytesIO()
    pil_image.new("RGB", (1920, 1080), (120, 120, 120)).save(buf, format="JPEG", quality=85)
    faces = eng.extract_faces(buf.getvalue(), det_thresh=0.50)
    assert len(faces) == 1
    assert faces[0]["det_score"] == 0.91
    assert faces[0]["bbox"] == [102, 122, 218, 258]
    # Verify sequence: 1 global (1920x1080) + 4 tiles (2x2) + 1 native-crop refinement (700x700)
    assert calls[0] == (1920, 1080)
    assert (700, 700) in calls[5:]


def test_doorbell_highres_unknown_face_never_triggers_indoor_privacy_shield_and_caps_vision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.application.biometric_presence import BiometricPresenceFusion
    from eva.application.household_head_settings import HouseholdHeadSettings
    from eva.operations import doorbell_reflex, protect_highres_capture

    mp_dir = tmp_path / "mp"
    hh = HouseholdHeadSettings(mp_dir)
    bio = BiometricPresenceFusion(mp_dir, hh)
    assert bio.is_privacy_shield_active()[0] is False

    ha_states = [
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "camera.doorbell_high", "state": "recording", "attributes": {"friendly_name": "Doorbell High"}},
        {"entity_id": "media_player.doorbell_speaker", "state": "idle", "attributes": {}},
    ]
    monkeypatch.setattr(doorbell_reflex, "ha_list_all_states", lambda url, tok: ha_states)

    low_jpg = _make_jpeg(640, 360)
    big_4k_jpg = _make_jpeg(3840, 2160) + (b"\x00" * 1_200_000)
    capped_jpg = _make_jpeg(1920, 1080)
    vision_seen_lens: list[int] = []

    class _FakeBridge:
        def analyze_frame(self, data: bytes, *, media_type: str = "image/jpeg", focus_hint: str | None = None) -> Any:
            vision_seen_lens.append(len(data))
            return SimpleNamespace(summary_nl="Een pakketbezorger met een doos staat voor de deur.")

    class _UnknownFaceStore:
        def analyze_image_bytes(self, raw: bytes) -> dict[str, Any]:
            return {
                "models_ready": True,
                "faces": [{"status": "unknown", "bbox": [100, 100, 280, 320], "det_score": 0.91, "oppervlak": 39600}],
            }

    monkeypatch.setattr(doorbell_reflex.HoloStageVisionBridge, "from_runtime_settings", classmethod(lambda cls: _FakeBridge()))
    monkeypatch.setattr(protect_highres_capture, "fit_jpeg_within_limit", lambda raw, max_bytes=1_100_000: capped_jpg)

    ctrl = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=mp_dir,
        face_store=_UnknownFaceStore(),  # type: ignore[arg-type]
        biometrics=bio,
        snapshot_capturer=lambda **kw: (CameraSnapshot("camera.doorbell_high", "image/jpeg", low_jpg, datetime.now(UTC)), "Doorbell"),
        highres_capturer=lambda **kw: (big_4k_jpg, "image/jpeg", "Doorbell"),
        tts_synthesizer=lambda txt: None,
    )
    monkeypatch.setattr(ctrl, "speak_on_doorbell", lambda *a, **kw: True)
    monkeypatch.setattr(ctrl, "_notify_household_telegram", lambda *a, **kw: 1)

    res = ctrl.handle_trigger("ring")
    assert res["status"] == "someone_home_notified"
    assert res["is_courier"] is True
    assert vision_seen_lens == [len(capped_jpg)]
    # Crucial: an outdoor courier/stranger on a 4K doorbell frame must NEVER activate the indoor privacy shield!
    assert bio.is_privacy_shield_active()[0] is False


def test_inspect_camera_keeps_scene_guard_first_and_handles_png_reencode_and_oversized_hr_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.operations import local_face_enrollment, protect_highres_capture

    low_jpg = _make_jpeg(640, 360)
    oversized_hr = _make_jpeg(3840, 2160) + (b"\x00" * 2_200_000)  # Exceeds CameraSnapshot's 2 MiB limit -> safe fallback
    long_prompt = "Herken je mij op deze camera? " + ("x" * 240)
    seen_focus: list[str] = []
    seen_mt: list[str] = []

    class _FakeStore:
        def analyze_image_bytes(self, image_bytes: bytes) -> dict[str, Any]:
            return {"models_ready": True, "faces": []}

    class _FakeVision:
        def analyze_frame(self, data: bytes, *, media_type: str = "image/jpeg", focus_hint: str | None = None) -> Any:
            seen_focus.append(str(focus_hint or ""))
            seen_mt.append(media_type)
            return SimpleNamespace(summary_nl="Rustige tuin.")

    monkeypatch.setattr(local_face_enrollment, "LocalFaceEnrollmentStore", _FakeStore)
    monkeypatch.setattr(protect_highres_capture, "capture_protect_highres_frame", lambda **kw: (oversized_hr, "application/octet-stream", "Garden"))

    buf = CameraSnapshotRingBuffer(tmp_path / "snaps")
    runtime = SimpleNamespace(_delegated_work_owner_service=None, _dashboard_owner_principal_id="owner-alpha")
    provider = CameraPhotoConversationActions(runtime_loader=lambda: runtime, buffer_factory=lambda: buf)
    monkeypatch.setattr(provider, "_vision_bridge", lambda _rt: _FakeVision())
    monkeypatch.setattr(provider, "_discover_all_cameras", lambda: [{"camera_entity_id": "camera.garden", "label": "Garden", "area_id": "garden"}])
    monkeypatch.setattr(
        provider,
        "_capture_any_camera",
        lambda all_cams, **kw: (CameraSnapshot("camera.garden", "image/jpeg", low_jpg, datetime.now(UTC)), "Garden"),
    )

    res = provider.execute(
        _owner_turn(),
        ConversationActionCall("call-guard-1", "send_camera_photo", {"operation": "inspect_camera", "area_or_hint": "garden", "prompt": long_prompt}),
    )
    out_guard: Any = res.output
    _assert_no_floats(out_guard)
    assert out_guard["status"] == "verified"
    assert out_guard["observations"][0]["used_highres_source"] is False
    # Scene guard is at the start so 280-char truncation in HoloStageVisionBridge cannot cut it off
    assert seen_focus[0].startswith("Beschrijf alleen omgeving")
    assert len(seen_focus[0][:280]) <= 280 and "lokale gezichtsherkenning" in seen_focus[0][:280]
    assert seen_mt == ["image/jpeg"]

    # Also verify large >1.1 MB PNG re-encoded by fit_jpeg_within_limit sends media_type='image/jpeg'
    seen_mt.clear()
    big_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 1_150_000)
    monkeypatch.setattr(protect_highres_capture, "fit_jpeg_within_limit", lambda raw, max_bytes=1_100_000: low_jpg)
    monkeypatch.setattr(
        provider,
        "_capture_any_camera",
        lambda all_cams, **kw: (CameraSnapshot("camera.garden", "image/png", big_png, datetime.now(UTC)), "Garden"),
    )
    res_png = provider.execute(
        _owner_turn(),
        ConversationActionCall("call-guard-2", "send_camera_photo", {"operation": "inspect_camera", "area_or_hint": "garden"}),
    )
    out_png: Any = res_png.output
    assert out_png["status"] == "verified"
    assert seen_mt == ["image/jpeg"]
