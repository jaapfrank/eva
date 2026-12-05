"""The Contact/Family device list tracks redeemed browser and Pocket sessions."""
import json
from pathlib import Path
from uuid import UUID

from fastapi.testclient import TestClient

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.bootstrap.pocket_device_approval import current_appliance_pocket_pairing_loader
from eva.operations.appliance_pocket_pairing import CurrentOwnerPocketPairings
from eva.operations.appliance_setup import ApplianceSetupService


CONTACT = "/internal/v1/appliance/contact"
PAIR = "/internal/v1/appliance/pair"
STATUS = "/internal/v1/appliance/status"
COOKIE = "eva_appliance_session"


def _service(tmp_path: Path) -> ApplianceSetupService:
    return ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=Path(__file__).resolve().parents[3],
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )


def _client(service: ApplianceSetupService, cookie: str | None = None) -> TestClient:
    return TestClient(
        create_appliance_wizard_app(service),
        base_url="http://127.0.0.1:8765",
        headers={"origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 51000),
        cookies={COOKIE: cookie} if cookie is not None else None,
    )


def test_owner_pocket_and_browser_appear_after_redemption_and_revoke_only_target(tmp_path: Path) -> None:
    service = _service(tmp_path)
    owner = _client(service)
    pocket = _client(service)
    browser = _client(service)
    assert owner.get(CONTACT).status_code == 401
    assert owner.post(PAIR, json={"code": service.initial_pairing_code()}).status_code == 204

    cellphone = owner.post(CONTACT + "/device", json={"label": "Mijn testtelefoon", "mode": "owner_pocket"}).json()
    laptop = owner.post(CONTACT + "/device", json={"label": "Mijn testlaptop", "mode": "owner_browser"}).json()
    assert owner.get(CONTACT).json()["device_grants"] == []

    long_code = cellphone["url"].split("#", 1)[1]
    assert pocket.post(PAIR, json={"code": long_code}).status_code == 204
    short_resp = browser.post("/internal/v1/appliance/koppel-code", json={"code": laptop["short_code"]})
    assert short_resp.status_code == 200 and short_resp.json()["redirect_path"] == "/"

    cookies = [c.cookies[COOKIE] for c in (owner, pocket, browser)]
    listed = owner.get(CONTACT).json()["device_grants"]
    by_mode = {row["form_factor"]: row for row in listed}
    assert by_mode.keys() == {"owner_pocket", "owner_browser"}
    assert by_mode["owner_pocket"]["label"] == "Mijn testtelefoon"
    assert by_mode["owner_browser"]["label"] == "Mijn testlaptop"
    assert long_code not in json.dumps(listed) and laptop["short_code"] not in json.dumps(listed)
    for row in listed:
        assert set(row) == {"grant_id", "label", "form_factor", "status", "expires_at"}
        assert row["grant_id"].startswith("aps_")
    for cookie in cookies:
        assert cookie not in json.dumps(listed)
        assert service._session_key_sha256(cookie) not in json.dumps(listed)

    restarted = _service(tmp_path)
    owner = _client(restarted, cookies[0])
    pocket = _client(restarted, cookies[1])
    browser = _client(restarted, cookies[2])
    assert sorted(owner.get(CONTACT).json()["device_grants"], key=lambda row: row["grant_id"]) == sorted(
        listed, key=lambda row: row["grant_id"]
    )
    target = CONTACT + "/device/" + by_mode["owner_pocket"]["grant_id"] + "/revoke"
    assert _client(restarted).post(target, json={}).status_code == 401
    assert pocket.get(STATUS).status_code == 200
    revoke = owner.post(target, json={})
    assert revoke.status_code == 200 and revoke.json()["device_grants"] == [by_mode["owner_browser"]]
    assert pocket.get(STATUS).status_code == 401
    assert owner.get(STATUS).status_code == 200
    assert browser.get(STATUS).status_code == 200
    assert _client(_service(tmp_path), cookies[1]).get(STATUS).status_code == 401


def test_legacy_cookie_survives_without_inventing_a_device_label(tmp_path: Path) -> None:
    service = _service(tmp_path)
    original = _client(service)
    assert original.post(PAIR, json={"code": service.initial_pairing_code()}).status_code == 204
    cookie = original.cookies[COOKIE]
    store = tmp_path / "workspace" / "sessions.private.json"
    previous_format = json.loads(store.read_text(encoding="utf-8"))
    previous_format.pop("paired_devices")
    store.write_text(json.dumps(previous_format), encoding="utf-8")
    restarted = _client(_service(tmp_path), cookie)
    assert restarted.get(STATUS).status_code == 200
    assert restarted.get(CONTACT).json()["device_grants"] == []


def test_core_pairing_reader_observes_real_wizard_pair_and_revoke(tmp_path: Path) -> None:
    service = _service(tmp_path)
    reader = CurrentOwnerPocketPairings(tmp_path / "workspace")
    load_core_pairing = current_appliance_pocket_pairing_loader(reader)
    owner = _client(service)
    pocket = _client(service)
    assert owner.post(PAIR, json={"code": service.initial_pairing_code()}).status_code == 204
    assert reader.for_browser(owner.cookies[COOKIE]) is None

    generated = owner.post(CONTACT + "/device", json={"label": "Phone", "mode": "owner_pocket"}).json()
    assert pocket.post(PAIR, json={"code": generated["url"].split("#", 1)[1]}).status_code == 204
    cookie = pocket.cookies[COOKIE]
    record = reader.for_browser(cookie)
    assert record is not None
    device = UUID(hex=record.grant_id.removeprefix("aps_"))
    pairing = load_core_pairing(device)
    assert pairing is not None and pairing.device_id == device

    revoke = owner.post(CONTACT + "/device/" + record.grant_id + "/revoke", json={})
    assert revoke.status_code == 200
    assert reader.for_browser(cookie) is None
    assert load_core_pairing(device) is None
    assert pocket.get(STATUS).status_code == 401
