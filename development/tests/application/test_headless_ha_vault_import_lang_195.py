"""End-to-end unit, API, and security tests for Issue #195:
Zero-UI Headless Home Assistant Pairing, Active-Screen Encrypted Vault Modal,
1-Time LAN Vault-Fill Link, Password Vault Importer & First-Boot Language Picker.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_ingress import (
    TelegramCoreReply,
    TelegramInboundMessage,
    TelegramIngressJob,
    TelegramIngressWorker,
    TelegramPrincipalBinding,
    TelegramPrincipalBindings,
)
from eva.operations.appliance_fastpath import ApplianceFastPathEngine
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.ha_headless_pairing import HeadlessHaPairingService
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.vault_fill_link import (
    mint_pending_vault_fill_link,
    verify_pending_vault_fill_token,
)
from eva.operations.vault_password_importer import execute_vault_import


def _make_service(tmp_path: Path) -> ApplianceSetupService:
    ws = tmp_path / "ws"
    rt = tmp_path / "rt"
    repo = Path(__file__).resolve().parents[3]
    return ApplianceSetupService(workspace=ws, repo_root=repo, runtime_root=rt, dry_run_apply=True,
                                 http_get_json=lambda _url: (0, None))


def _paired_client(service: ApplianceSetupService) -> TestClient:
    app = create_appliance_wizard_app(service)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 53100))
    r = client.post("/internal/v1/appliance/pair-local", headers={"Origin": "http://127.0.0.1:8765"}, json={})
    assert r.status_code == 204
    return client


def test_headless_ha_hue_button_and_p1_one_step_pairing(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    hub = UniversalIntegrationHub(rt)
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    hue_pressed = {"ok": False}

    def fake_ha(method: str, path: str, payload: dict[str, Any] | None) -> tuple[int, Any]:
        calls.append((method, path, payload))
        if method == "GET" and path == "/api/config/config_entries/flow":
            return 200, [
                {
                    "flow_id": "flow_hue_01",
                    "handler": "hue",
                    "step_id": "link",
                    "context": {"source": "zeroconf", "title_placeholders": {"name": "Hue Bridge Woonkamer"}},
                },
                {
                    "flow_id": "flow_p1_02",
                    "handler": "homewizard",
                    "step_id": "confirm",
                    "context": {"source": "zeroconf", "title_placeholders": {"name": "P1 Meter"}},
                },
            ]
        if method == "GET" and path == "/api/config/config_entries/entry":
            return 200, [{"entry_id": "ent_weather", "domain": "met", "title": "Thuis Weer", "state": "loaded"}]
        if path == "/api/config/config_entries/flow/flow_hue_01":
            if method == "GET":
                return 200, {"type": "form", "flow_id": "flow_hue_01", "handler": "hue", "step_id": "link", "data_schema": []}
            if not hue_pressed["ok"]:
                return 200, {
                    "type": "form",
                    "flow_id": "flow_hue_01",
                    "handler": "hue",
                    "step_id": "link",
                    "data_schema": [],
                    "errors": {"base": "register_failed"},
                }
            return 200, {
                "type": "create_entry",
                "flow_id": "flow_hue_01",
                "handler": "hue",
                "title": "Philips Hue Woonkamer",
                "result": {"entry_id": "ent_hue_1"},
            }
        if path == "/api/config/config_entries/flow/flow_p1_02":
            if method == "GET":
                return 200, {"type": "form", "flow_id": "flow_p1_02", "handler": "homewizard", "step_id": "confirm", "data_schema": []}
            return 200, {
                "type": "create_entry",
                "flow_id": "flow_p1_02",
                "handler": "homewizard",
                "title": "HomeWizard P1 Meter",
                "result": {"entry_id": "ent_p1_1"},
            }
        return 404, {}

    svc = HeadlessHaPairingService(rt, requester=fake_ha, hub=hub)
    disc = svc.discover_flows()
    assert disc["ok"] is True
    assert len(disc["flows"]) == 2
    assert "ronde knop" in disc["flows"][0]["spoken_offer_nl"]

    # 1. Start Philips Hue pairing with a follow-up goal -> opens button_only active-screen card
    step1 = svc.start_or_advance_pairing("philips hue", goal_nl="Zet de woonkamerlampen gezellig warm aan")
    assert step1["status"] == "awaiting_physical_button"
    pend = hub.get_pending_connection()
    assert pend is not None and pend["service_kind"] == "ha_config_flow" and pend["button_only"] is True

    # 2. Confirm before physical button is pressed -> stays in awaiting_physical_button
    step2 = svc.start_or_advance_pairing("knop")
    assert step2["status"] == "awaiting_physical_button"

    # 3. Physical Hue button pressed -> pairs & returns resumed_goal_nl!
    hue_pressed["ok"] = True
    step3 = svc.start_or_advance_pairing("knop")
    assert step3["ok"] is True and step3["status"] == "paired"
    assert step3["resumed_goal_nl"] == "Zet de woonkamerlampen gezellig warm aan"
    assert hub.get_pending_connection() is None

    # 4. P1 smart meter pairs in a single zero-input confirmation step!
    p1_res = svc.start_or_advance_pairing("p1 meter")
    assert p1_res["ok"] is True and p1_res["status"] == "paired"
    assert "HomeWizard P1 Meter" in p1_res["title"]


def test_headless_ha_credential_form_security_and_fastpath_role_guard(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    hub = UniversalIntegrationHub(rt)

    def fake_ha(method: str, path: str, payload: dict[str, Any] | None) -> tuple[int, Any]:
        if method == "GET" and path == "/api/config/config_entries/flow":
            return 200, []
        if method == "GET" and path == "/api/config/config_entries/entry":
            return 200, []
        if method == "POST" and path == "/api/config/config_entries/flow":
            return 200, {
                "type": "form",
                "flow_id": "flow_cam_99",
                "handler": "reolink",
                "step_id": "user",
                "data_schema": [
                    {"name": "host", "type": "string", "required": True, "default": "192.168.1.50"},
                    {"name": "username", "type": "string", "required": True, "default": "admin"},
                    {"name": "password", "type": "string", "required": True, "default": "SHOULD_NOT_ECHO"},
                ],
            }
        if method == "POST" and path == "/api/config/config_entries/flow/flow_cam_99":
            assert payload == {"host": "192.168.1.50", "username": "admin", "password": "CamVaultSecret!42"}
            return 200, {"type": "create_entry", "flow_id": "flow_cam_99", "handler": "reolink", "title": "Voordeur Reolink"}
        return 404, {}

    svc = HeadlessHaPairingService(rt, requester=fake_ha, hub=hub)
    # Blocked handlers and invalid flow_ids must be rejected
    with pytest.raises(PermissionError):
        svc.start_or_advance_pairing("shell_command")
    with pytest.raises(ValueError):
        svc.start_or_advance_pairing(flow_id="../states")

    form_step = svc.start_or_advance_pairing("reolink")
    assert form_step["status"] == "awaiting_screen_input"
    pw_field = next(f for f in form_step["fields"] if f["name"] == "password")
    assert pw_field["input_type"] == "password"
    assert pw_field["default"] == ""  # Default secret values never echoed!

    done = svc.start_or_advance_pairing(
        flow_id="flow_cam_99",
        user_input={"host": "192.168.1.50", "username": "admin", "password": "CamVaultSecret!42"},
    )
    assert done["ok"] is True and done["status"] == "paired"
    # Secret mirrored encrypted into PreLlmCredentialVault
    stored_u, stored_s = hub.vault.use_secret_for_approved_device(
        device_id="ha_reolink", is_device_approved=True, callback=lambda u, s: (u, s)
    )
    assert stored_u == "admin" and stored_s == "CamVaultSecret!42"

    # FastPath role guard: non-gezinshoofd (e.g. 'bekende' or 'gezin') cannot trigger HA pairing
    hh = HouseholdHeadSettings(rt / "work" / "model-providers")
    hh.update_member_or_invite(action="upsert_member", display_name="Kind", role="gezin")
    hh.update_member_or_invite(action="upsert_member", display_name="Buurman", role="bekende")
    fp = ApplianceFastPathEngine(runtime_root=rt, ha_config_loader=lambda: {"enabled": True, "url": "http://127.0.0.1:8123"})
    assert fp._try_fast_headless_ha_pairing_turn("koppel philips hue", owner_name="Buurman") is None
    assert fp._try_fast_headless_ha_pairing_turn("koppel philips hue", owner_name="Kind") is None


def test_password_vault_importer_formats_masking_and_guest_block(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    client = _paired_client(svc)
    hub = svc._integration_hub()

    bw_json = json.dumps({
        "items": [
            {
                "type": 1,
                "name": "Somtoday Schoolrooster",
                "login": {
                    "username": "leerling@example.nl",
                    "password": "UltraSecretBwPassword!1",
                    "uris": [{"uri": "https://elo.somtoday.nl"}],
                },
            },
            {
                "type": 1,
                "name": "Verwijderd Item",
                "deletedDate": "2026-01-01T00:00:00Z",
                "login": {"username": "x", "password": "DeletedSecret!2"},
            },
        ]
    })
    prev = client.post(
        "/internal/v1/appliance/living/vault-import",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"content": bw_json, "filename": "bitwarden.json", "mode": "preview"},
    )
    assert prev.status_code == 200
    prev_raw = prev.text
    assert "UltraSecretBwPassword!1" not in prev_raw
    assert "DeletedSecret!2" not in prev_raw
    assert "leerling@example.nl" not in prev_raw  # Masked to l***@example.nl!
    cands = prev.json()["candidates"]
    assert len(cands) == 1 and cands[0]["username_masked"] == "l***@example.nl"

    imp = client.post(
        "/internal/v1/appliance/living/vault-import",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"content": bw_json, "filename": "bitwarden.json", "mode": "import", "selected_ids": [cands[0]["candidate_id"]]},
    )
    assert imp.status_code == 200 and imp.json()["imported_count"] == 1
    u_som, s_som = hub.vault.use_secret_for_approved_device(
        device_id="somtoday_schoolrooster", is_device_approved=True, callback=lambda u, s: (u, s)
    )
    assert u_som == "leerling@example.nl" and s_som == "UltraSecretBwPassword!1"

    # LastPass CSV & 1Password CSV also parse cleanly
    lp_csv = "url,username,password,extra,name,grouping,fav\nhttps://nas.local:5001,admin,LpSecret!99,,Thuis NAS,Thuis,0\n"
    lp_res = execute_vault_import(hub, raw_content=lp_csv, filename="lastpass.csv", mode="import", import_all=True)
    assert lp_res["imported_count"] == 1
    op_csv = "Title,Website,Username,Password\nZonnepanelen Portal,https://solar.example.com,zon@example.nl,OpSecret!77\n"
    op_res = execute_vault_import(hub, raw_content=op_csv, filename="1password.csv", mode="import", import_all=True)
    assert op_res["imported_count"] == 1

    # Guest mode blocks vault import with 403
    st_doc = svc._load_state()
    st_doc["guest_mode_active"] = True
    svc._save_state(st_doc)
    blocked = client.post(
        "/internal/v1/appliance/living/vault-import",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"content": lp_csv, "mode": "preview"},
    )
    assert blocked.status_code == 403


def test_active_screen_modal_one_time_lan_link_pinning_and_telegram_redaction(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    client = _paired_client(svc)
    hub = svc._integration_hub()

    hub.record_connection_request({
        "service_id": "somtoday_api",
        "title": "Somtoday Rooster",
        "service_kind": "rest_api",
        "default_url": "https://api.somtoday.nl",
        "auth_mode": "bearer_token",
        "instructions_nl": "Vul je Somtoday-wachtwoord veilig in.",
        "doel_na_koppeling": "Haal het rooster voor morgen op",
    })

    # Active on both /wand and Stage snapshots, without leaking fill_token_sha256
    link = mint_pending_vault_fill_link(svc.runtime_root, base_origin="http://127.0.0.1:8765")
    assert link is not None and "/kluis-invullen/vlt_" in link
    token = link.rsplit("/", 1)[-1]

    wall_snap = client.get("/internal/v1/appliance/wall-dashboard/snapshot").json()
    assert wall_snap["pending_connection"]["service_id"] == "somtoday_api"
    assert "fill_token_sha256" not in json.dumps(wall_snap)

    # Unpaired phone on LAN can open the 1-time link (no-referrer header!) and submit ONLY for pinned service_id
    unpaired = TestClient(create_appliance_wizard_app(svc), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 53101))
    page = unpaired.get(f"/kluis-invullen/{token}")
    assert page.status_code == 200 and page.headers.get("referrer-policy") == "no-referrer"

    # Attempt to hijack service_id in POST body is ignored because endpoint pins pending["service_id"]!
    sub = unpaired.post(
        f"/internal/v1/appliance/vault-fill/{token}",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={
            "service_id": "home_assistant",
            "base_url": "https://api.somtoday.nl",
            "secret": "SomtodayToken!123",
            "skip_probe": True,
        },
    )
    assert sub.status_code == 200
    sub_doc = sub.json()
    assert sub_doc["service_id"] == "somtoday_api"
    assert sub_doc["resumed_goal_nl"] == "Haal het rooster voor morgen op"

    # Single-use: replaying the same token immediately fails with 403!
    replay = unpaired.get(f"/internal/v1/appliance/vault-fill/{token}")
    assert replay.status_code == 403
    with pytest.raises(PermissionError):
        verify_pending_vault_fill_token(svc.runtime_root, token)

    # Guest mode scrubs pending_connection & integrations on both Stage and /wand
    hub.record_connection_request({
        "service_id": "priv_mail",
        "title": "Privé Mail",
        "service_kind": "email",
        "default_url": "imaps://imap.example.nl",
        "auth_mode": "imap_password",
        "instructions_nl": "Wachtwoord",
    })
    st_doc = svc._load_state()
    st_doc["guest_mode_active"] = True
    svc._save_state(st_doc)
    assert svc.wall_dashboard_snapshot()["pending_connection"] is None
    stage_guest = svc.living_stage_snapshot()
    assert stage_guest["integrations"]["pending_request"] is None
    assert stage_guest["integrations"]["services"] == []
    assert stage_guest["integrations"]["knowledge_bank"] == []


class _VaultIngressStore:
    def __init__(self) -> None:
        self.offset = 0
        self.admitted_texts: list[str] = []
        self.stored_replies: list[str] = []

    def next_offset(self) -> int:
        return self.offset

    def admit(self, msg: TelegramInboundMessage, *, principal_id: str, **_kw: Any) -> TelegramIngressJob:
        self.offset = msg.update_id + 1
        self.admitted_texts.append(msg.text or "")
        return TelegramIngressJob(msg, principal_id, "ingress_admitted", 1)

    def prepare_reply(self, job: TelegramIngressJob, reply: TelegramCoreReply, **_kw: Any) -> TelegramIngressJob:
        assert job.phase == "ingress_admitted"
        self.stored_replies.append(reply.text)
        return replace(job, phase="reply_prepared", revision=2, reply=reply)

    def claim_delivery(self, job: TelegramIngressJob, **_kw: Any) -> TelegramIngressJob:
        assert job.phase == "reply_prepared"
        return replace(job, phase="delivery_claimed", revision=3)

    def acknowledge_delivery(self, job: TelegramIngressJob, provider_message_id: str, *, now: datetime) -> None:
        assert job.phase == "delivery_claimed" and provider_message_id


def test_telegram_owner_dm_appends_vault_link_only_to_outgoing_not_store() -> None:
    delivered: list[str] = []
    store = _VaultIngressStore()

    class FakeProvider:
        def poll(self, *, offset: int) -> list[TelegramInboundMessage]:
            return [
                TelegramInboundMessage(
                    update_id=1, chat_id="1001", message_id=10, sender_id=1001,
                    occurred_at=datetime(2026, 12, 7, 11, 0, tzinfo=UTC),
                    text="Koppel mijn schoolportaal",
                )
            ] if offset == 0 else []

        def send_reply(self, _msg: TelegramInboundMessage, text: str) -> str:
            delivered.append(text)
            return "55"

    class FakeCore:
        def respond(self, _msg: TelegramInboundMessage, *, principal_id: str, audience: MemoryAudience) -> TelegramCoreReply:
            return TelegramCoreReply("tg:1001", "tg:1001:10", "Ik heb het koppelvak klaargezet.", "h" * 64)

    bindings = TelegramPrincipalBindings((TelegramPrincipalBinding(1001, "owner", ("1001",)),))
    worker = TelegramIngressWorker(
        FakeProvider(),  # type: ignore[arg-type]
        FakeCore(),  # type: ignore[arg-type]
        store,  # type: ignore[arg-type]
        bindings,
        pending_vault_marker_reader=lambda: "before:0",
        pending_vault_link_provider=lambda pid, before: (
            "https://192.168.10.20:8766/kluis-invullen/vlt_abcdefghijklmnopqrstuvwxyz123456"
            if pid == "owner" and before == "before:0"
            else None
        ),
    )
    assert worker.run_once() == "processed"
    assert len(delivered) == 1 and "vlt_abcdefghijklmnopqrstuvwxyz123456" in delivered[0]
    assert len(store.stored_replies) == 1 and "vlt_" not in store.stored_replies[0]


def test_first_boot_language_picker_syncs_ui_character_and_voice(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    client = _paired_client(svc)

    setup_html = client.get("/beheer").text
    assert "lang-quick-pill" in setup_html
    assert 'data-lang="de-DE"' in setup_html
    assert 'data-lang="es-ES"' in setup_html

    for code, expected_short, expected_voice in (
        ("de-DE", "de", "de-DE-KatjaNeural"),
        ("fr-FR", "fr", "fr-FR-DeniseNeural"),
        ("es-ES", "es", "es-ES-ElviraNeural"),
        ("en-US", "en", "en-US-JennyNeural"),
        ("nl-NL", "nl", "nl-NL-FennaNeural"),
    ):
        r = client.post(
            "/internal/v1/appliance/language",
            headers={"Origin": "http://127.0.0.1:8765"},
            json={"language": code},
        )
        assert r.status_code == 200
        d = r.json()
        assert d["language"] == code
        assert d["short_code"] == expected_short
        assert d["tts_voice"] == expected_voice

    assert svc.wall_dashboard_snapshot()["language"] == "nl-NL"
    assert svc.living_stage_snapshot()["household"]["language"] == "nl-NL"


def test_reviewer_security_regressions_195(tmp_path: Path) -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.operations.ha_headless_pairing import is_headless_ha_blocked
    from eva.operations.vault_fill_link import VAULT_FILL_PAGE_HTML

    svc = _make_service(tmp_path)
    hub = svc._integration_hub()

    # 1. DOM XSS & strict CSP on /kluis-invullen/{token}
    assert "innerHTML" not in VAULT_FILL_PAGE_HTML
    assert "stage?.household?.language || 'nl-NL'" in IMMERSIVE_STAGE_HTML

    hub.record_connection_request({
        "service_id": "school_portal",
        "title": "School Portaal",
        "service_kind": "rest_api",
        "default_url": 'https://school.example.nl/"autofocus="1',
        "auth_mode": "bearer_token",
        "instructions_nl": "Vul in",
    })
    link = mint_pending_vault_fill_link(svc.runtime_root, base_origin="http://127.0.0.1:8765")
    assert link is not None
    tok = link.rsplit("/", 1)[-1]
    unpaired = TestClient(create_appliance_wizard_app(svc), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 53109))
    resp_page = unpaired.get(f"/kluis-invullen/{tok}")
    csp = resp_page.headers.get("content-security-policy", "")
    assert "ws:" not in csp and "wss:" not in csp and "frame-ancestors 'none'" in csp

    # 2. Protocol mutation (ssh:// / smb://) on rest_api vault-fill is rejected with 400
    bad_proto = unpaired.post(
        f"/internal/v1/appliance/vault-fill/{tok}",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"base_url": "ssh://192.168.1.1", "secret": "pw"},
    )
    assert bad_proto.status_code == 400

    # 3. Multi-step HA flow over 1-time vlt_ token preserves token across 2FA step & coerces bool/int
    step_state = {"phase": 1}

    def fake_multistep_ha(method: str, path: str, payload: dict[str, Any] | None) -> tuple[int, Any]:
        if path == "/api/config/config_entries/flow/flow_bad":
            return 200, {"type": "form", "flow_id": "flow_bad", "handler": "shell_command", "data_schema": []}
        if path == "/api/config/config_entries/flow/flow_2fa":
            if step_state["phase"] == 1:
                assert payload == {"port": 8443, "verify_ssl": True}
                step_state["phase"] = 2
                return 200, {
                    "type": "form", "flow_id": "flow_2fa", "handler": "reolink", "step_id": "2fa",
                    "data_schema": [{"name": "code", "type": "string", "required": True}],
                }
            assert payload == {"code": "654321"}
            return 200, {"type": "create_entry", "flow_id": "flow_2fa", "handler": "reolink", "title": "Camera 2FA"}
        return 404, {}

    ha_svc = HeadlessHaPairingService(svc.runtime_root, requester=fake_multistep_ha, hub=hub)
    with pytest.raises(PermissionError):
        ha_svc.start_or_advance_pairing(flow_id="flow_bad", user_input={})

    hub.record_connection_request({
        "service_id": "ha_flow_reolink",
        "title": "Reolink",
        "service_kind": "ha_config_flow",
        "default_url": "ha://config_flow/flow_2fa",
        "auth_mode": "ha_flow",
        "instructions_nl": "Stap 1",
        "ha_flow_id": "flow_2fa",
        "ha_handler": "reolink",
        "button_only": False,
        "flow_fields": [
            {"name": "port", "label_nl": "Poort", "input_type": "number", "value_type": "integer", "required": True},
            {"name": "verify_ssl", "label_nl": "SSL", "input_type": "boolean", "value_type": "boolean", "required": False},
        ],
    })
    link2 = mint_pending_vault_fill_link(svc.runtime_root, base_origin="http://127.0.0.1:8765")
    assert link2 is not None
    tok2 = link2.rsplit("/", 1)[-1]
    res_s1 = ha_svc.start_or_advance_pairing(flow_id="flow_2fa", user_input={"port": "8443", "verify_ssl": "true"})
    assert res_s1["status"] == "awaiting_screen_input"
    # Token is still valid for Step 2 (2FA code)!
    assert verify_pending_vault_fill_token(svc.runtime_root, tok2)["service_id"] == "ha_flow_reolink"
    res_s2 = ha_svc.start_or_advance_pairing(flow_id="flow_2fa", user_input={"code": "654321"})
    assert res_s2["status"] == "paired"
    with pytest.raises(PermissionError):
        verify_pending_vault_fill_token(svc.runtime_root, tok2)

    # 4. HA web password does not overwrite secrets/home-assistant-token, and vault_only registers in list_services()
    sec_dir = svc.runtime_root / "secrets"
    sec_dir.mkdir(parents=True, exist_ok=True)
    ha_tok_file = sec_dir / "home-assistant-token"
    ha_tok_file.write_text("existing-good-jwt-token", encoding="utf-8")
    csv_mix = (
        "name,url,username,password\n"
        "Home Assistant Web,http://homeassistant.local:8123,jaap,WebLoginPass!1\n"
        "Losse Wifi Code,,wifi,WifiGeheim!2\n"
    )
    execute_vault_import(hub, raw_content=csv_mix, filename="bw.csv", mode="import", import_all=True)
    assert ha_tok_file.read_text(encoding="utf-8") == "existing-good-jwt-token"
    sids = {s["service_id"] for s in hub.list_services()}
    assert "losse_wifi_code" in sids
    assert hub.execute_service("losse_wifi_code", "summary", {})["ok"] is True

    # 5. Incoming Telegram messages containing vlt_... tokens are redacted before reaching Core or store
    seen_core_texts: list[str] = []

    class CheckInCore:
        def respond(self, msg: TelegramInboundMessage, *, principal_id: str, audience: MemoryAudience) -> TelegramCoreReply:
            seen_core_texts.append(msg.text or "")
            return TelegramCoreReply("c", "m", "ok", "a" * 64)

    class SingleMsgProvider:
        def poll(self, *, offset: int) -> list[TelegramInboundMessage]:
            return [
                TelegramInboundMessage(
                    update_id=9, chat_id="1001", message_id=99, sender_id=1001,
                    occurred_at=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
                    text="Deze link werkte: https://192.168.1.5:8766/kluis-invullen/vlt_secretToken1234567890abcdef",
                )
            ] if offset == 0 else []

        def send_reply(self, *_a: Any) -> str:
            return "1"

    ms = _VaultIngressStore()
    w = TelegramIngressWorker(
        SingleMsgProvider(),  # type: ignore[arg-type]
        CheckInCore(),  # type: ignore[arg-type]
        ms,  # type: ignore[arg-type]
        TelegramPrincipalBindings((TelegramPrincipalBinding(1001, "owner", ("1001",)),)),
    )
    assert w.run_once() == "processed"
    assert "vlt_secretToken" not in seen_core_texts[0] and "vlt_[REDACTED]" in seen_core_texts[0]
    assert "vlt_secretToken" not in ms.admitted_texts[0]

    # 6. Runtime appliance-state.json guest_mode_active blocks is_headless_ha_blocked directly
    rt_priv = svc.runtime_root / "private"
    rt_priv.mkdir(parents=True, exist_ok=True)
    (rt_priv / "appliance-state.json").write_text(json.dumps({"guest_mode_active": True}), encoding="utf-8")
    assert is_headless_ha_blocked(svc.runtime_root) is True


def test_ha_pooled_transport_and_assist_ws_consolidation_75(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify #75 consolidated HA REST/WS callers use shared pooled ha_http_request & websockets.sync."""
    from contextlib import contextmanager

    from eva.adapters.connectors.home_assistant_rooms import ha_http_request, ha_ws_url
    from eva.operations.appliance_setup import ApplianceSetupService
    from eva.operations.ha_headless_pairing import HeadlessHaPairingService
    from eva.operations.mcp_plugins import UniversalIntegrationHub
    from eva.providers.home_assistant import HomeAssistantProviderSettings
    from eva.providers.home_assistant_capabilities import HomeAssistantCapabilityProfile

    # 1. Canonical HA WebSocket URL builder & fail-closed ha_http_request URL/port validation
    assert ha_ws_url("http://192.168.1.10:8123/") == "ws://192.168.1.10:8123/api/websocket"
    assert ha_ws_url("https://ha.example.test/sub/") == "wss://ha.example.test:443/sub/api/websocket"
    assert ha_ws_url("http://[::1]:8123") == "ws://[::1]:8123/api/websocket"
    with pytest.raises(ValueError):
        ha_ws_url("ftp://bad.local")
    with pytest.raises(ValueError):
        ha_ws_url("http://ha.local:99999")
    for bad_url in ("", "ftp://ha.local:8123", "file:///etc/passwd", "http:///api", "http://ha.local:99999"):
        assert ha_http_request(bad_url, "secret_tok", "GET", "/api/") == (0, {}, b"")

    # 2. _sync_ha_assist_pipeline_ws uses websockets.sync.client.connect (no raw socket / CERT_NONE)
    sent_frames: list[dict[str, Any]] = []
    connect_calls: list[tuple[str, dict[str, Any]]] = []
    replies = iter([
        json.dumps({"type": "auth_required"}),
        json.dumps({"type": "auth_ok"}),
        json.dumps({"id": 1, "type": "result", "success": True, "result": {"pipelines": [], "preferred_pipeline": None}}),
        json.dumps({"id": 2, "type": "result", "success": True, "result": {"id": "pl_eva2"}}),
        json.dumps({"id": 3, "type": "result", "success": True}),
    ])

    class FakeWs:
        def recv(self, timeout: float | None = None) -> str:
            return next(replies)

        def send(self, text: str) -> None:
            sent_frames.append(json.loads(text))

    @contextmanager
    def fake_ws_connect(url: str, **kwargs: Any):
        connect_calls.append((url, kwargs))
        yield FakeWs()

    monkeypatch.setattr("websockets.sync.client.connect", fake_ws_connect)
    ws_out = ApplianceSetupService._sync_ha_assist_pipeline_ws(
        ha_url="http://ha.local:8123",
        ha_token="tok_test",
        conv_entity_id="conversation.eva2_voice",
        old_entry_ids=[],
        states_list=[{"entity_id": "stt.eva_wyoming", "state": "idle"}],
        language="nl-NL",
    )
    assert ws_out["synced"] is True
    assert ws_out["preferred_set"] is True
    assert ws_out["pipeline_id"] == "pl_eva2"
    assert connect_calls == [("ws://ha.local:8123/api/websocket", {"open_timeout": 2.5, "close_timeout": 2.0, "max_size": 2 * 1024 * 1024})]
    assert [f.get("type") for f in sent_frames] == [
        "auth",
        "assist_pipeline/pipeline/list",
        "assist_pipeline/pipeline/create",
        "assist_pipeline/pipeline/set_preferred",
    ]

    # 3. HeadlessHaPairingService._ha_request delegates to pooled ha_http_request
    pairing_calls: list[tuple[str, str, str]] = []

    def fake_pairing_http(base_url: str, token: str, method: str, path: str, **_kw: Any):
        pairing_calls.append((base_url, method, path))
        if path.endswith("/down"):
            return 0, {}, b""
        return 200, {}, b'[{"flow_id":"fl_1","handler":"hue"}]'

    rt = tmp_path / "rt75"
    (rt / "secrets").mkdir(parents=True, exist_ok=True)
    (rt / "secrets" / "home-assistant-token").write_text("ha_tok_75", encoding="utf-8")
    monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", "http://ha.local:8123")
    monkeypatch.setattr("eva.operations.ha_headless_pairing.ha_http_request", fake_pairing_http)
    svc = HeadlessHaPairingService(rt)
    st_ok, data_ok = svc._ha_request("GET", "/api/config/config_entries/flow")
    assert st_ok == 200 and isinstance(data_ok, list) and data_ok[0]["handler"] == "hue"
    st_down, data_down = svc._ha_request("GET", "/api/config/config_entries/down")
    assert st_down == 0 and data_down == {"error": "ha_unreachable"}
    assert len(pairing_calls) == 2

    # 4. HomeAssistantCapabilityProfile._read_config delegates to pooled ha_http_request & enforces boundaries
    monkeypatch.setattr(
        "eva.providers.home_assistant_capabilities.ha_http_request",
        lambda *_a, **_kw: (200, {}, b'{"version":"2026.12.0"}'),
    )
    prof = HomeAssistantCapabilityProfile(
        HomeAssistantProviderSettings(
            endpoint_url="http://ha.local:8123",
            credential="tok_cap",
            effects_enabled=False,
            effect_allowlist=(),
            effect_principal_sha256_allowlist=(),
            event_domains=(),
            api_enabled=True,
        )
    )
    assert prof._read_config(timeout=3.0) == {"version": "2026.12.0"}
    monkeypatch.setattr(
        "eva.providers.home_assistant_capabilities.ha_http_request",
        lambda *_a, **_kw: (502, {}, b"bad gateway"),
    )
    with pytest.raises(RuntimeError, match="boundary failed"):
        prof._read_config(timeout=3.0)

    # 5. VaultTransportsMixin HA REST uses pooled ha_http_request and handles unreachable (status 0)
    monkeypatch.setattr(
        "eva.operations.mcp_plugins.vault_transports.ha_http_request",
        lambda *_a, **_kw: (0, {}, b""),
    )
    hub = UniversalIntegrationHub(rt)
    res_down = hub._exec_home_assistant_direct("request", {"method": "GET", "path": "/api/states"})
    assert res_down["ok"] is False and res_down["status"] == "unreachable" and res_down["http_status"] == 0
    monkeypatch.setattr(
        "eva.operations.mcp_plugins.vault_transports.ha_http_request",
        lambda *_a, **_kw: (200, {}, b'{"message":"API running."}'),
    )
    res_up = hub._exec_home_assistant_direct("request", {"method": "GET", "path": "/api/"})
    assert res_up["ok"] is True and res_up["http_status"] == 200 and res_up["data"] == {"message": "API running."}




def test_malformed_health_reply_preserves_other_services_and_guest_view(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    requests = []

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/health":
                self.wfile.write(b"GET /health HTTP/1.1\r\n\r\n")
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ready":true}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Health) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            service = ApplianceSetupService(
                workspace=tmp_path / "ws", repo_root=Path(__file__).resolve().parents[3],
                runtime_root=tmp_path / "rt", dry_run_apply=True,
                hindsight_url=url, core_base_url=url, dashboard_proxy_url=url,
            )
            hub = service._integration_hub()
            hub.record_connection_request({
                "service_id": "private_fixture", "title": "Synthetic account", "service_kind": "rest_api",
                "default_url": "https://service.invalid", "auth_mode": "bearer_token",
                "instructions_nl": "Test", "doel_na_koppeling": "Test",
            })
            assert hub.get_pending_connection()
            state = service._load_state()
            state["guest_mode_active"] = True
            service._save_state(state)
            status = service._runtime_health()
            assert "/health" in requests
            assert status["hindsight_healthy"] is False
            assert status["core_ready"] is True and status["dashboard_proxy_ready"] is True
            stage = service.living_stage_snapshot()
            assert stage["household"]["guest_mode_active"] is True
            assert stage["integrations"]["pending_request"] is None
            assert stage["integrations"]["services"] == []
        finally:
            server.shutdown()
            thread.join(timeout=3)
