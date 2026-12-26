"""Private wall and personal model handoff. No external traffic or actual school records."""
from datetime import datetime, UTC, timedelta
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import create_autospec
import json

import pytest
from fastapi.testclient import TestClient

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.adapters.connectors.somtoday import publish
from eva.application.appliance_setup import ApplianceSetupPort
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.bootstrap import school_day

API = "/internal/v1/appliance/wall-dashboard/school"


@pytest.fixture
def display(tmp_path, monkeypatch):
    cfg = dict(enabled=True, sync=True, student="Sam", principal="p", binding="b",
               directory=str(tmp_path), wall=True, legacy_displays=["old"], display_grants=["approved"])
    (tmp_path / "profile").mkdir(mode=0o700)
    file = tmp_path / "prefs"
    file.write_text(json.dumps({"school": cfg}))
    monkeypatch.setenv("EVA_FAMILY_LIFE_FILE", str(file))
    row = dict(status="active", role="gezin", principal_id="p", principal_binding_id="b", display_name="Sam")
    monkeypatch.setattr(HouseholdHeadSettings, "status", lambda *a, **k: {"members": [row]})
    monkeypatch.setattr("eva.operations.wall_dashboard.wall_guest", lambda s, state: s.guest)
    service = create_autospec(ApplianceSetupPort, instance=True)
    service.configure_mock(guest=False, _model_providers_dir=lambda: tmp_path, _load_state=dict,
        client_permitted=lambda host: True, is_paired_session=lambda k: k in ("wall", "old", "phone", "laptop"),
        wall_as_default_kiosk=lambda: True, _session_key_sha256=lambda k: k, _lock=Lock(),
        _paired_devices={"wall": SimpleNamespace(form_factor="main_display", grant_id="approved"),
                         "phone": SimpleNamespace(form_factor="pocket")})
    first = {"subject": "Frans", "when": "2026-03-10", "average": "7,3", "result": "6,8"}
    now = datetime.now(UTC)
    publish(tmp_path, cfg, {"sections": ["grades"], "grades": [first]}, now - timedelta(minutes=6))
    rows = [{"subject": "Latijn", "when": "2026-03-12", "result": "5,2"},
            {"subject": "Engels", "when": "2026-03-11", "result": "8,6"}, first]
    publish(tmp_path, cfg, {"sections": ["grades"], "grades": rows}, now - timedelta(minutes=2))
    with TestClient(create_appliance_wizard_app(service)) as client:
        yield client, service, row, cfg


def test_display_session_and_membership_are_required_for_every_read(display):
    client, service, member, cfg = display
    assert client.get(API).status_code == 401
    ua = {"user-agent": "WebView EvaUnifiDisplay/2.3"}
    for device in ("phone", "laptop", "old"):
        client.cookies.set("eva_appliance_session", device)
        headers = {} if device == "old" else ua
        assert client.get(API, headers=headers).status_code == 403
        assert API not in client.get("/wand", headers=headers).text
    assert client.get(API, headers=ua).status_code == 200
    client.cookies.set("eva_appliance_session", "wall")
    for path in ("/wand", "/?kiosk=1", "/?kiosk=1&stage=1"):
        page = client.get(path).text
        assert API + ".js" in page and "Latijn" not in page
    assert client.get(API + ".js").status_code == 200
    for headers in ({"origin": "null"}, {"sec-fetch-site": "cross-site"}):
        assert client.get(API, headers=headers).status_code == 403
    response = client.get(API)
    assert "no-store" in response.headers["cache-control"]
    body = response.json()
    assert set(body) == {"available", "student", "checked_at", "sections", "grades", "work", "lessons"}
    assert body["available"] and [r.get("new", False) for r in body["grades"]] == [True, True, False]
    service.guest = True
    assert client.get(API).status_code == 403
    service.guest = False
    member["principal_binding_id"] = "different"
    assert client.get(API).status_code == 403
    member["principal_binding_id"] = "b"
    Path(cfg["directory"], "school.json").unlink()
    assert client.get(API).json() == {"available": False}


def test_real_main_display_pairing_survives_restart_and_can_be_revoked(display, tmp_path, monkeypatch):
    from tests.api.test_appliance_wizard import _service
    from eva.adapters.api.wall_school import _display
    service = _service(tmp_path)
    cfg = display[-1]
    monkeypatch.setattr(service, "_main_display_status", lambda *a, **k: {"https_origin": "https://eva.invalid"})
    monkeypatch.setattr(service, "living_stage_snapshot", lambda **k: {})
    codes = service.save_main_display_config({"label": "Keuken"})
    for token in (service.exchange_pairing_code(codes["pairing_code"], client_key="one"),
                  service.redeem_short_pair_code(codes["short_code"], client_key="two")["session_id"]):
        reloaded = _service(tmp_path)
        request = SimpleNamespace(cookies={"cookie": token}, headers={})
        assert reloaded.is_paired_session(token)
        assert not _display(reloaded, request, "cookie")
        key = reloaded._session_key_sha256(token)
        cfg["display_grants"].append(reloaded._paired_devices[key].grant_id)
        (tmp_path / "prefs").write_text(json.dumps({"school": cfg}))
        assert _display(reloaded, request, "cookie")
        monkeypatch.setattr(reloaded, "_holostage_grants_list", lambda: [])
        reloaded.revoke_device_pairing(reloaded._paired_devices[key].grant_id)
        assert not _service(tmp_path).is_paired_session(token)


def test_blocked_school_profile_explains_wait_only_to_an_authorized_display(display):
    client, service, _, cfg = display
    profile = Path(cfg["directory"], "profile")
    lock = profile / "SingletonLock"
    lock.symlink_to("synthetic-browser-123")
    client.cookies.set("eva_appliance_session", "wall")
    assert client.get(API).json() == {"available": False, "reason": "profile_locked"}
    service.guest = True
    assert client.get(API).status_code == 403
    service.guest = False
    client.cookies.set("eva_appliance_session", "phone")
    assert client.get(API).status_code == 403
    client.cookies.set("eva_appliance_session", "wall")
    lock.unlink()
    assert client.get(API).json()["available"]


@pytest.mark.parametrize("change", ["guest", "student", "display"])
def test_school_revocation_during_read_rejects_the_pending_response(display, monkeypatch, change):
    client, service, member, _ = display
    client.cookies.set("eva_appliance_session", "wall")
    original = school_day.snapshot

    def revoke(*args):
        data = original(*args)
        assert data
        if change == "guest":
            service.guest = True
        elif change == "student":
            member["status"] = "inactive"
        else:
            service._paired_devices.clear()
        return data

    monkeypatch.setattr(school_day, "snapshot", revoke)
    response = client.get(API)
    assert response.status_code == 403
    assert "Latijn" not in response.text and "7,3" not in response.text
