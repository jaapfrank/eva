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
from eva.operations.appliance_pocket_approval_ipc import PocketApprovalClient, PocketApprovalServer
from eva.operations.appliance_pocket_pairing import CurrentOwnerPocketPairings
from tests.api.test_appliance_paired_devices import CONTACT, COOKIE, PAIR, _service
from tests.bootstrap.test_pocket_device_approval import FakeTimeline


PATH = "/internal/v1/appliance/pocket/private"
ORIGIN = "https://127.0.0.1:8766"


@pytest.fixture(params=["direct", "ipc"])
def appliance(tmp_path, monkeypatch, request):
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
    backend = BrowserPocketApproval(records, approval)
    workspace = tmp_path / "workspace"
    workspace.chmod(0o700)
    bridge = None
    if request.param == "ipc":
        bridge = PocketApprovalServer(workspace, backend.dispatch_from_wizard)
        adapter = PocketApprovalClient(workspace)
    else:
        adapter = backend
    if bridge is not None:
        request.addfinalizer(bridge.close)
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

    return service, admin, paired, client, confirm, timeline, current_owner, stamp, (adapter, backend)


def test_exact_paired_browser_sees_private_challenge_once_and_revocation(appliance):
    _, admin, paired, _, confirm, timeline, _, stamp, _ = appliance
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


def test_legacy_voice_upload_cannot_enter_core_from_any_appliance_session(appliance, monkeypatch):
    service, admin, paired, client, confirm, _, _, _, _ = appliance
    phone = paired()
    other = paired("owner_browser")
    grant = next(row["grant_id"] for row in admin.get(CONTACT).json()["device_grants"]
                 if row["form_factor"] == "owner_pocket")
    assert confirm(phone.post(PATH, json={}).json()["code"]) == "approved"

    def unexpected_proxy(**_kwargs):
        pytest.fail("A legacy upload must not contact Core")
    monkeypatch.setattr(service, "open_dashboard_stream", unexpected_proxy)

    sync = "/internal/v1/appliance/living/memory-sync"
    retired = "/internal/v1/dashboard/conversation/remember-voice"
    body = {"channel": "Live Spraak", "client_id": "test-client", "user_text": "synthetic input"}
    assert client().post(sync, json=body).status_code == 401
    assert client().post(retired, json=body).status_code == 401
    for browser in (phone, other):
        assert browser.post(sync, json=body).json() == {
            "ok": True, "stored": False, "reason": "activity_only",
        }
        assert browser.post(retired, json=body).status_code == 410
    assert not (service._model_providers_dir() / "stage-recent-turns.json").exists()
    assert admin.post(CONTACT + "/device/" + grant + "/revoke", json={}).status_code == 200
    assert phone.post(sync, json=body).status_code == 401


def test_cannot_initiate_from_non_pocket_missing_origin_http_or_without_authority(appliance):
    service, admin, paired, client, _, timeline, current_owner, _, _ = appliance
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

@pytest.mark.parametrize("outcome", ["accepted", "revoked", "unconfirmed", "withdrawn", "rebound", "malformed"])
def test_pocket_real_route_voice_bridge_and_telegram_receipt(appliance, tmp_path, monkeypatch, outcome):
    import asyncio
    from hashlib import sha256
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from eva.adapters.api.pocket_voice import install_pocket_voice
    from eva.adapters.connectors.telegram import TelegramBotApiAdapter, TelegramProactiveDelivery
    from eva.application.conversation import GroundedReply
    from eva.application.telegram_ingress import TelegramPrincipalBinding, TelegramPrincipalBindings
    from eva.operations.appliance_pocket_voice import PocketVoiceHandoff, confirm_pocket_voice_witness
    from eva.operations.appliance_realtime_voice import CodexVoiceCall, _CURRENT_CODEX_VOICE_CALL
    from eva.providers import telegram_contacts
    from tests.api.test_appliance_maintenance_status import _serve
    from tests.providers.test_telegram_contacts import command

    service, admin, paired, _, confirm, _, _, _, (approval, backend) = appliance
    phone = paired()
    laptop = paired("owner_browser")
    assert confirm(phone.post(PATH, json={}).json()["code"]) == "approved"
    grant_id = next(x["grant_id"] for x in admin.get(CONTACT).json()["device_grants"]
        if x["form_factor"] == "owner_pocket")
    workspace = tmp_path / "workspace"
    workspace.chmod(0o700)
    bridge = PocketVoiceHandoff(
        workspace, approval.current_voice_device,
        current_pairing=approval.current_pairing_device if isinstance(approval, PocketApprovalClient) else None,
    )
    monkeypatch.setattr(service, "private_pocket_handoff", bridge)
    transcript = "Stuur mij via Telegram: de proef is klaar."
    outgoing = "De proef is klaar."
    delivery = []
    profiles = []
    provider = FastAPI(docs_url=None)

    @provider.post("/bot123456:fixture/getChat")
    async def get_chat(request: Request):
        payload = await request.json()
        profiles.append(payload)
        # Both bindings deliberately use the same label. The owner is selected
        # by the trusted is_caller field, not by a Telegram display name.
        return {"ok": True, "result": {
            "id": int(payload["chat_id"]), "type": "private", "first_name": "Fixture",
        }}

    @provider.post("/bot123456:fixture/sendMessage")
    async def send_message(request: Request):
        payload = await request.json()
        delivery.append(payload)
        if outcome == "unconfirmed":
            # The sink accepted the body, but the client never receives proof
            # that it was delivered. A blind retry would add another row.
            return JSONResponse({"ok": False}, status_code=503)
        return JSONResponse({"ok": True, "result": {
            "message_id": 77, "chat": {"id": 100, "type": "private"}, "text": payload["text"],
        }})
    received = []
    observed = []
    retained = []
    owner_binding_id, other_binding_id = uuid4(), uuid4()

    class Runtime:
        def admit_voice_turn(self, turn):
            return turn

        def respond(self, turn):
            received.append(turn.conversation_id)
            accepted = telegram_contacts.TelegramContacts(
                authority=telegram_contacts.TelegramContactAuthority(
                    lambda source: "owner" if source == turn else None,
                    tenant_id=str(uuid4()), installation_id=str(uuid4()), owner_id="owner", pocket_only=True,
                ),
                load_source=lambda _source: turn,
                bindings=lambda: TelegramPrincipalBindings((
                    TelegramPrincipalBinding(100, "owner", ("100",), str(owner_binding_id)),
                    TelegramPrincipalBinding(123, "other", ("123",), str(other_binding_id)),
                )),
                credential=lambda: "123456:fixture", configuration_sha256="a" * 64,
                ensure_running=lambda _source: None,
            )
            contacts = command(accepted, turn, telegram_contacts.LIST, {})
            listed = asyncio.run(accepted.execute(contacts))
            assert asyncio.run(accepted.observe(contacts, listed)).disposition == "verified"
            listed_result = listed.details.get("result")
            assert isinstance(listed_result, dict)
            rows = listed_result.get("contacts")
            assert isinstance(rows, list) and len(rows) == 2
            own = [entry for entry in rows if isinstance(entry, dict) and entry.get("is_caller") is True]
            assert len(own) == 1 and isinstance(own[0]["contact_ref"], str)
            request = command(accepted, turn, telegram_contacts.SEND, {
                "contact_ref": own[0]["contact_ref"], "text": outgoing, "request_quote": transcript,
            })
            if outcome == "revoked":
                assert admin.post(CONTACT + "/device/" + grant_id + "/revoke", json={}).status_code == 200
            dispatch = asyncio.run(accepted.execute(request))
            proof = asyncio.run(accepted.observe(request, dispatch))
            assert proof.disposition == "verified"
            observed.append(dispatch.provider_ref)
            return GroundedReply(turn.conversation_id, turn.message_id, "Telegram heeft het bericht aangenomen.",
                (), "2026-12-05T00:00:00Z", "fixture")

        def after_response(self, turn, reply):
            assert turn.audience.kind == "private_person"
            assert turn.principal_id == "owner"
            assert turn.conversation_id == reply.conversation_id
            retained.append(turn.message_id)
            if outcome == "withdrawn":
                assert admin.post(CONTACT + "/device/" + grant_id + "/revoke", json={}).status_code == 200
            if outcome == "rebound":
                assert bridge.bind("phone", phone.cookies[COOKIE])

    core = FastAPI(docs_url=None)
    def claim(ticket, digest):
        return confirm_pocket_voice_witness(workspace, ticket=ticket, digest=digest, operation="claim")

    def check(ticket, digest, device):
        assert confirm_pocket_voice_witness(workspace, ticket=ticket, digest=digest, operation="check") == device
        assert backend.dispatch_from_wizard("voice", device) == {"approved": True}

    install_pocket_voice(core, runtime=Runtime(), tenant_id="test-tenant", installation_id="test-install",
                        principal_id="owner", claim=claim, check=check)
    client = TestClient(core, client=("127.0.0.1", 51000))
    monkeypatch.setattr(service, "_find_realtime_api_key", lambda _provider: None)
    monkeypatch.setattr(service, "_fast_realtime_stage_snapshot", lambda _state: {})

    def negotiate(**kwargs):
        media = kwargs["media"]
        return {"backend": "chatgpt_codex_webrtc", "session_id": kwargs["client_id"],
                "media": media, **({"turn_token": "fixture"} if media == "input" else {})}
    monkeypatch.setattr(service._realtime_hub, "negotiate_openai_or_codex_webrtc", negotiate)
    path = "/internal/v1/appliance/living/realtime/webrtc"
    try:
        microphone = {"offer_sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n",
                      "for_live_call": True, "core_voice": 1}
        desk = laptop.post(path, json={**microphone, "client_id": "desk",
                                      "private_pocket_cookie": phone.cookies[COOKIE]})
        assert desk.status_code == 200 and "private_pocket" not in desk.json()
        shared_call = CodexVoiceCall("desk", lambda: None)
        with bridge.issue(shared_call, transcript) as rejected:
            assert rejected is None
        warm = phone.post(path, json={**microphone, "client_id": "warm", "for_live_call": False})
        assert warm.status_code == 200 and "private_pocket" not in warm.json()
        for sid, invalid in (("opaque", {"offer_sdp": "phone"}), ("missing", {"for_live_call": True}),
                             ("implicit", {"offer_sdp": microphone["offer_sdp"]})):
            blocked = phone.post(path, json={**invalid, "client_id": sid, "core_voice": 1})
            assert blocked.status_code == (409 if sid == "missing" else 200) and "private_pocket" not in blocked.json()
            with bridge.issue(CodexVoiceCall(sid, lambda: None), transcript) as rejected:
                assert rejected is None
        start = phone.post(path, json={**microphone, "client_id": "phone"})
        assert start.status_code == 200 and start.json()["private_pocket"] is True
        active_call = CodexVoiceCall("phone", lambda: None)
        with bridge.issue(active_call, transcript) as ticket:
            assert ticket is not None
            wrong = client.post("/internal/v1/pocket-voice/turn", json={"text": "Other words"},
                headers={"Authorization": "Bearer " + ticket})
            assert wrong.status_code == 403
            assert claim(ticket, sha256(transcript.encode()).hexdigest())
            replay = client.post("/internal/v1/pocket-voice/turn", json={"text": transcript},
                headers={"Authorization": "Bearer " + ticket})
            assert replay.status_code == 403
        with _serve(provider) as api_base_url, _serve(core) as core_base_url:
            monkeypatch.setattr(service, "core_base_url", core_base_url)
            monkeypatch.setattr(telegram_contacts, "TelegramBotApiAdapter",
                lambda **kwargs: TelegramBotApiAdapter(api_base_url=api_base_url, **kwargs))
            monkeypatch.setattr(telegram_contacts, "TelegramProactiveDelivery",
                lambda **kwargs: TelegramProactiveDelivery(api_base_url=api_base_url, **kwargs))
            if outcome == "malformed":
                from http.client import BadStatusLine
                send = service._send_pocket_voice_to_core

                def broken_response(ticket, text):
                    send(ticket, text)
                    raise BadStatusLine("fixture")

                monkeypatch.setattr(service, "_send_pocket_voice_to_core", broken_response)
            token = _CURRENT_CODEX_VOICE_CALL.set(active_call)
            try:
                reply = service._execute_codex_voice_delegation(transcript)
            finally:
                _CURRENT_CODEX_VOICE_CALL.reset(token)
        assert service._foreground_work.age() is None
        assert len(received) == 1 and received[0].startswith("voice:pocket:")
        assert profiles == [{"chat_id": "100"}, {"chat_id": "123"}]
        if outcome == "revoked":
            assert "niet bevestigen" in reply
            assert not delivery and not observed and not retained
        else:
            assert delivery == [{"chat_id": "100", "disable_notification": True, "text": outgoing}]
            if outcome == "unconfirmed":
                assert "niet bevestigen" in reply
                assert not observed and not retained
            else:
                if outcome in {"withdrawn", "rebound", "malformed"}:
                    assert reply == "Ik kan niet bevestigen wat er met je privéopdracht is gebeurd."
                else:
                    assert reply == "Telegram heeft het bericht aangenomen."
                assert observed == ["telegram:100:77"]
                assert len(retained) == 1 and retained[0].startswith("voice:pocket:")
    finally:
        bridge.close()
