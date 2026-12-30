"""Private camera lifecycle, using synthetic byte fixtures and no connected devices."""
from datetime import UTC, datetime, timedelta
import hashlib
import json
import stat
from unittest.mock import patch

import pytest

from eva.adapters.connectors import camera_snapshot_buffer as camera
from eva.adapters.connectors.camera_observer import discover_cameras
from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
from eva.private_files import private_lock, replace_private_bytes


NOW = datetime(2026, 1, 1, tzinfo=UTC)


def frame(label=b"first", at=NOW):
    return CameraSnapshot("camera.synthetic", "image/jpeg", b"\xff\xd8\xff" + label, at)


def test_one_frozen_frame_one_digest():
    raw = bytearray(b"\xff\xd8\xffsynthetic")
    snapshot = CameraSnapshot("camera.synthetic", "image/jpeg", raw, NOW)  # type: ignore[arg-type]
    expected = hashlib.sha256(raw).hexdigest()
    raw[-1] = 0
    with patch.object(hashlib, "sha256", wraps=hashlib.sha256) as digest:
        assert snapshot.sha256 == snapshot.sha256 == expected
        digest.assert_called_once_with(snapshot.data)
    assert snapshot.data != raw and isinstance(snapshot.data, bytes)


@pytest.mark.parametrize("damage", ["mode", "symlink", "corrupt", "oversize", "contract"])
def test_failed_index_preflight_never_writes_or_evicts_a_frame(tmp_path, damage):
    directory = tmp_path / "archive"
    ring = camera.CameraSnapshotRingBuffer(directory, max_items=1)
    first = ring.record_snapshot(frame(), now=NOW)
    image = directory / first["filename"]
    index = directory / "index.json"
    original = index.read_bytes()
    if damage == "symlink":
        target = tmp_path / "elsewhere"
        index.rename(target)
        index.symlink_to(target)
    elif damage == "mode":
        index.chmod(0o644)
    elif damage == "contract":
        index.write_text('{"contract":"unrelated","items":[]}')
    elif damage == "oversize":
        with index.open("r+b") as output:
            output.truncate(camera._INDEX_LIMIT + 1)
    else:
        index.write_bytes(b"{")
    with patch.object(ring, "_write_private_bytes", wraps=ring._write_private_bytes) as write:
        with pytest.raises((OSError, ValueError)):
            ring.record_snapshot(frame(b"next"), now=NOW)
        write.assert_not_called()
    assert list(directory.glob("*.jpg")) == [image]
    assert image.read_bytes() == frame().data
    if damage == "symlink":
        assert index.is_symlink() and index.read_bytes() == original


@pytest.mark.parametrize("repeat", [True, False])
def test_failed_index_publication_preserves_previous_snapshot(tmp_path, repeat):
    ring = camera.CameraSnapshotRingBuffer(tmp_path, max_items=1, ttl_seconds=60)
    first = ring.record_snapshot(frame(), now=NOW)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    later = NOW + timedelta(seconds=61)
    with patch.object(ring, "_save_entries_unlocked", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            ring.record_snapshot(frame(b"first" if repeat else b"next", later), now=later)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert ring.get_snapshot(first["snapshot_id"], now=NOW) is not None


def test_repeated_frame_refreshes_once_and_damaged_frame_is_repaired(tmp_path):
    ring = camera.CameraSnapshotRingBuffer(tmp_path, max_items=2, ttl_seconds=60)
    first = ring.record_snapshot(frame(), now=NOW)
    path = tmp_path / first["filename"]
    later = NOW + timedelta(seconds=61)
    with patch.object(ring, "_write_private_bytes", wraps=ring._write_private_bytes) as write:
        ring.record_snapshot(frame(at=later), camera_label="Ingang", now=later)
        assert [c.args[0].name for c in write.call_args_list] == ["index.json"]
    assert path.read_bytes() == frame().data
    row, = ring.list_recent(now=later)
    assert row["camera_label"] == "Ingang" and "filename" not in row
    path.write_bytes(b"damaged")
    assert ring.get_snapshot(now=later) is None
    ring.record_snapshot(frame(at=later), now=later)
    found = ring.get_snapshot(now=later)
    assert found is not None and found[1] == frame().data and "filename" not in found[0]
    assert ring.list_recent(now=later + timedelta(seconds=61)) == [] and not path.exists()


def test_legacy_index_is_readable_and_new_size_limit_is_atomic(tmp_path, monkeypatch):
    ring = camera.CameraSnapshotRingBuffer(tmp_path)
    row = ring.record_snapshot(frame(), now=NOW)
    index = tmp_path / "index.json"
    original = json.dumps({"items": [row]}, indent=2).encode()
    index.write_bytes(original)
    assert ring.get_snapshot(now=NOW)
    monkeypatch.setattr(camera, "_INDEX_LIMIT", len(original))
    with pytest.raises(ValueError, match="too large"):
        ring.record_snapshot(frame(b"next"), now=NOW)
    assert index.read_bytes() == original and len(list(tmp_path.glob("*.jpg"))) == 1


def test_private_lock_keeps_existing_directory_permissions_and_refuses_aliases(tmp_path):
    parent = tmp_path / "existing"
    parent.mkdir(mode=0o755)
    before = parent.stat().st_mode
    lock = parent / "new" / "state" / ".lock"
    with private_lock(lock):
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in (lock.parent, lock.parent.parent))
    assert parent.stat().st_mode == before
    link = tmp_path / "alias"
    link.symlink_to(parent, target_is_directory=True)
    with pytest.raises(PermissionError), private_lock(link / "newer" / ".lock"):
        pytest.fail("directory alias must not be followed")
    lock.unlink()
    target = tmp_path / "other"
    target.write_bytes(b"keep")
    lock.symlink_to(target)
    with pytest.raises(PermissionError), private_lock(lock):
        pytest.fail("lock alias must not be followed")
    with pytest.raises(PermissionError):
        replace_private_bytes(lock, b"wrong", sync="required", reject_symlink=True)
    assert target.read_bytes() == b"keep" and lock.is_symlink()


def test_one_authenticated_inventory_supplies_labels_without_changing_triggers():
    registry = [{"entity_id": "camera.gate", "device_id": "d"},
                {"entity_id": "binary_sensor.motion", "device_id": "d", "translation_key": "motion"}]
    states = [{"entity_id": "camera.gate", "attributes": {"friendly_name": "Entree"}},
              {"entity_id": "binary_sensor.motion"}, {"entity_id": "camera.orphan"},
              {"entity_id": "camera.low_resolution"}, {"entity_id": "camera.off", "state": "unavailable"},
              {"entity_id": "sensor.other"}]
    labels = {}
    ordinary = discover_cameras(registry, states)
    together = discover_cameras(registry, states, labels=labels)
    assert together.revision == ordinary.revision and together.devices == ordinary.devices
    assert labels == camera.native_text().camera_labels(states) == {"camera.gate": "Entree", "camera.orphan": "camera.orphan"}


def test_missing_registry_keeps_rest_camera_discovery(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("synthetic")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_TOKEN_FILE", str(token))
    monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", "http://synthetic.invalid")
    with patch.object(camera.HomeAssistantCameraDiscovery, "discover", side_effect=OSError), \
            patch.object(camera, "_fetch_ha_state_cameras", return_value={"camera.synthetic": "Test"}) as fetch:
        assert camera.discover_configured_cameras()[0]["label"] == "Test"
        fetch.assert_called_once()
