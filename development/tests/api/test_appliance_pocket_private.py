"""Exercise the browser entry point without real Telegram or Postgres traffic."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.application.conversation import ConversationTurn
from eva.bootstrap.pocket_device_approval import (
    BrowserPocketApproval, PocketDeviceApproval, current_appliance_pocket_pairing_loader,
)
from eva.operations.appliance_pocket_pairing import CurrentOwnerPocketPairings
from tests.api.test_appliance_paired_devices import CONTACT, COOKIE, PAIR, _service
from tests.bootstrap.test_pocket_device_approval import FakeTimeline


PATH = "/internal/v1/appliance/pocket/private"
ORIGIN = "https://127.0.0.1:8766"


@pytest.fixture
def appliance(tmp_path, monkeypatch):
    service = _service(tmp_path)
    records = CurrentOwnerPocketPairings(tmp_path / "workspace")
    owner, tenant, installation = uuid4(), str(uuid4()), str(uuid4())
    current_owner = [owner]
    stamp = [datetime.now(UTC).replace(microsecond=0)]
    timeline = FakeTimeline()
    approval = PocketDeviceApproval(
        sa.create_engine("postgresql+psycopg://localhost/synthetic"),
        tenant_id=tenant, installation_id=installation,
        load_pairing=current_appliance_pocket_pairing_loader(records),
        current_owner_binding=lambda: current_owner[0],
        verify_telegram_owner=lambda _turn, user, _chat: current_owner[0] if user == 100 else None,
        clock=lambda: stamp[0],
    )
    monkeypatch.setattr(approval.timeline, "load_with_events", timeline.load)
    monkeypatch.setattr(approval.timeline, "create_thread", timeline.create_thread)
    monkeypatch.setattr(approval.timeline, "transition", timeline.transition)
    adapter = BrowserPocketApproval(records, approval)
    app = create_appliance_wizard_app(service, pocket_approval=adapter)
    origin = {"origin": ORIGIN}

    def client():
        return TestClient(app, base_url=ORIGIN, headers=origin, client=("127.0.0.1", 51000))

    admin = client()
    assert admin.post(PAIR, json={"code": service.initial_pairing_code()}).status_code == 204

    def paired(mode="owner_pocket"):
        screen = client()
        issued = admin.post(CONTACT + "/device", json={"label": "Fixture", "mode": mode}).json()
        assert screen.post(PAIR, json={"code": issued["url"].split("#", 1)[1]}).status_code == 204
        return screen

    def confirm(code):
        turn = ConversationTurn.private(
            tenant, installation, "telegram:100", "telegram:100", "synthetic-message",
            f"POCKET JA {code}", "2026-12-05T00:00:00Z",
        )
        return approval.confirm_message(turn, telegram_user_id=100, chat_id="100")

    return service, admin, paired, client, confirm, timeline, current_owner, stamp


def test_exact_paired_browser_sees_private_challenge_once_and_revocation(appliance):
    _, admin, paired, _, confirm, timeline, _, stamp = appliance
    phone = paired()
    first_id = admin.get(CONTACT).json()["device_grants"][0]["grant_id"]
    second = paired()
    assert phone.get(PATH).json() == second.get(PATH).json() == {"state": "needs_confirmation"}
    stamp[0] += timedelta(days=2)
    created = phone.post(PATH, json={})
    assert created.status_code == 201
    assert created.headers["cache-control"] == "no-store"
    assert created.headers["referrer-policy"] == "no-referrer"
    code = created.json()["code"]
    status = phone.get(PATH)
    assert status.json()["state"] == "pending" and code not in status.text
    assert phone.post(PATH, json={}).status_code == 409
    assert confirm(code) == "approved"
    assert code not in repr(timeline.rows)
    approved = phone.get(PATH).json()
    assert approved["state"] == "approved"
    expires = datetime.fromisoformat(approved["expires_at"])
    assert timedelta(days=27) < expires - stamp[0] < timedelta(days=30)
    assert second.get(PATH).json() == {"state": "needs_confirmation"}
    assert admin.post(CONTACT + "/device/" + first_id + "/revoke", json={}).status_code == 200
    assert phone.get(PATH).status_code == 401


def test_cannot_initiate_from_non_pocket_missing_origin_http_or_without_authority(appliance):
    service, admin, paired, client, _, timeline, current_owner, _ = appliance
    phone = paired()
    laptop = paired("owner_browser")
    assert client().post(PATH, json={}).status_code == 401
    assert admin.get(PATH + "?pocket=1").json() == {"state": "re_pair"}
    assert laptop.get(PATH).status_code == 403
    assert phone.post(PATH, json={"grant_id": "untrusted"}).status_code == 400
    assert phone.post(PATH, headers={"origin": "https://other.invalid"}, json={}).status_code == 403
    assert phone.post(PATH, headers={"origin": ""}, json={}).status_code == 403
    headers = {"cookie": f"{COOKIE}={phone.cookies[COOKIE]}"}
    plaintext = TestClient(phone.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 51000))
    assert plaintext.get(PATH, headers=headers).status_code == 403
    disabled = TestClient(create_appliance_wizard_app(service), base_url=ORIGIN,
        headers={**headers, "origin": ORIGIN}, client=("127.0.0.1", 51000))
    assert disabled.get(PATH).status_code == 503
    assert disabled.post(PATH, json={}).json() == {"state": "unavailable"}
    current_owner[0] = None
    assert phone.get(PATH).status_code == 503
    assert phone.post(PATH, json={}).json() == {"state": "unavailable"}
    assert timeline.rows == {}
