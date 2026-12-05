from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import pytest

from eva.operations.appliance_pocket_pairing import CurrentOwnerPocketPairings


def _write_snapshot(workspace: Path, payload: dict) -> None:
    draft = workspace / "new-sessions.json"
    draft.write_text(json.dumps(payload), encoding="utf-8")
    draft.replace(workspace / "sessions.private.json")


def test_reader_observes_pair_expiry_and_revoke_without_reconstruction(tmp_path):
    now = [100.0]
    reader = CurrentOwnerPocketPairings(tmp_path, clock=lambda: now[0])
    device = uuid4()
    key = sha256(b"synthetic-pocket-cookie").hexdigest()
    grant = f"aps_{device.hex}"
    payload = {
        "contract": "EvaApplianceSessions/v1",
        "sessions": {key: 120},
        "paired_devices": {key: {"grant_id": grant, "form_factor": "owner_pocket", "label": "Phone"}},
    }
    assert reader.for_device(device) is None
    _write_snapshot(tmp_path, payload)
    record = reader.for_browser("synthetic-pocket-cookie")
    assert record is not None
    assert (record.grant_id, record.expires_at_epoch) == (grant, 120)
    assert reader.for_device(device) == record
    assert reader.for_browser("different-browser") is None
    assert reader.for_browser(key) is None
    now[0] = 120
    assert reader.for_device(device) is None
    assert reader.for_browser("synthetic-pocket-cookie") is None

    now[0] = 105
    _write_snapshot(tmp_path, {**payload, "sessions": {}, "paired_devices": {}})
    assert reader.for_device(device) is None
    assert reader.for_browser("synthetic-pocket-cookie") is None
    new_device = uuid4()
    new_key = sha256(b"new-synthetic-cookie").hexdigest()
    _write_snapshot(tmp_path, {
        **payload, "sessions": {new_key: 130},
        "paired_devices": {
            new_key: {"grant_id": f"aps_{new_device.hex}", "form_factor": "owner_pocket", "label": "Phone"},
        },
    })
    assert reader.for_device(new_device) is not None
    assert reader.for_device(device) is None


@pytest.mark.parametrize("kind", ["legacy", "browser", "duplicate", "missing-session", "wrong-contract", "broken-json", "oversize"])
def test_only_current_unambiguous_managed_pocket_is_accepted(tmp_path, kind):
    reader = CurrentOwnerPocketPairings(tmp_path, clock=lambda: 100.0)
    device = uuid4()
    key = sha256(b"synthetic-pocket-cookie").hexdigest()
    other = sha256(b"other-cookie").hexdigest()
    entry = {"grant_id": f"aps_{device.hex}", "form_factor": "owner_pocket", "label": "Phone"}
    sessions = {key: 120, other: 120}
    devices = {key: entry}
    if kind == "legacy":
        devices.clear()
    elif kind == "browser":
        entry["form_factor"] = "owner_browser"
    elif kind == "duplicate":
        devices[other] = {**entry, "form_factor": "owner_browser"}
    elif kind == "missing-session":
        sessions.pop(key)
    contract = "unknown" if kind == "wrong-contract" else "EvaApplianceSessions/v1"
    if kind in {"broken-json", "oversize"}:
        (tmp_path / "sessions.private.json").write_text("{" if kind == "broken-json" else " " * 65537)
    else:
        _write_snapshot(tmp_path, {"contract": contract, "sessions": sessions, "paired_devices": devices})
    assert reader.for_browser("synthetic-pocket-cookie") is None
    assert reader.for_device(device) is None
