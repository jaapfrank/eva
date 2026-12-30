"""Camera and preview share one transport with separate failure and access policies."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
from eva.bootstrap.holostage_runtime import HoloStageConversationActions
from eva.operations.appliance_setup import ApplianceSetupService


def test_controller_snapshot_is_bound_to_the_same_camera_and_preserves_tls(monkeypatch, tmp_path):
    hub = Mock()
    hub._load_service_cfg.return_value = {"base_url": "https://camera.invalid/", "verify_tls": True}
    hub._get_credentials.return_value = ("fixture", "fixture")
    hub._unifi_headers.return_value = {"Accept": "application/json"}
    image = b"\xff\xd8\xff" + bytes(600)
    ok = 200, {"content-type": "image/jpeg; encoding=binary"}, image
    hub._http_request.side_effect = [(200, {}, bytes(512)), ok, OSError("offline"), ok]
    monkeypatch.setattr("eva.operations.appliance_mcp_gateway.UniversalIntegrationHub", lambda _: hub)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "work/model-providers"))
    tool = CameraPhotoConversationActions(lambda: None)
    entity = "protect:house:yard-5"
    match = {"camera_entity_id": entity, "label": "Tuin"}
    photo, label = tool._capture_any_camera([match], camera_entity_id=entity)
    assert (photo.entity_id, photo.data, label) == ("camera.protect_yard_5", image, "Tuin")
    setup = object.__new__(ApplianceSetupService)
    monkeypatch.setattr(setup, "_integration_hub", lambda: hub)
    assert setup._fetch_single_camera_bytes(entity, {}) == (image, "image/jpeg")
    calls = hub._http_request.call_args_list
    assert [c.args[2] for c in calls] == [
        "/proxy/protect/integration/v1/cameras/yard-5/snapshot",
        "/proxy/protect/api/cameras/yard-5/snapshot?force=true",
    ] * 2
    assert all(c.args[:2] == ("https://camera.invalid", "GET") and c.kwargs["verify_tls"] is True for c in calls)
    assert hub._unifi_headers.return_value == {"Accept": "application/json"}
    hub._http_request.side_effect = OSError("offline")
    with pytest.raises(OSError):
        tool._capture_any_camera([match], camera_entity_id=entity)
    assert setup._fetch_single_camera_bytes(entity, {}) == (None, "image/jpeg")


def test_invalid_camera_id_never_reaches_transport():
    hub = Mock()
    for key in ("", "..", "id/other", "id?text", "a" * 129):
        assert native_text().camera_snapshot(hub, "fixture", key, True) == (None, "image/jpeg")
    assert not hub.mock_calls


def test_member_camera_right_never_grants_screen_access(monkeypatch):
    runtime = SimpleNamespace(_dashboard_owner_principal_id="owner")
    photo = CameraPhotoConversationActions(lambda: runtime)
    stage = HoloStageConversationActions(lambda: runtime)
    member = Mock(return_value=True)
    monkeypatch.setattr(photo, "_is_verified_household_member", member)
    turn = SimpleNamespace(audience=SimpleNamespace(kind="private_person"), principal_id="member")
    for channel in ("household:guest:example", "telegram:-42"):
        turn.conversation_id = channel
        assert not photo.available_for(turn) and not stage.available_for(turn)
    member.assert_not_called()
    turn.conversation_id = "household:member:example"
    assert photo.available_for(turn) and not stage.available_for(turn)
    member.return_value = False
    turn.conversation_id, turn.principal_id = "dashboard:example", "owner"
    assert photo.available_for(turn) and stage.available_for(turn)
    runtime._delegated_work_owner_service = Mock()
    runtime._delegated_work_owner_service.available_for.return_value = False
    assert not photo.available_for(turn) and not stage.available_for(turn)
