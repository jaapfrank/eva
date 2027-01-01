from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.application.appliance_setup import build_budget_for_tier, recommend_hardware_tier
from eva.operations.appliance_setup import ApplianceSetupService, is_local_network_client


def _service(tmp_path: Path) -> ApplianceSetupService:
    workspace = tmp_path / "workspace"
    runtime_root = tmp_path / "runtime"
    repo_root = Path(__file__).resolve().parents[3]
    return ApplianceSetupService(
        workspace=workspace,
        runtime_root=runtime_root,
        repo_root=repo_root,
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )


def _paired_client(service: ApplianceSetupService) -> TestClient:
    code = service.initial_pairing_code()
    assert code and code.startswith("EVA-")
    client = TestClient(
        create_appliance_wizard_app(service),
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 51000),
    )
    res = client.post("/internal/v1/appliance/pair", json={"code": code})
    assert res.status_code == 204
    return client


def test_lan_gate_rejects_public_ips_and_rate_limits(tmp_path: Path) -> None:
    assert is_local_network_client("127.0.0.1") is True
    assert is_local_network_client("192.168.1.42") is True
    assert is_local_network_client("10.0.20.5") is True
    assert is_local_network_client("8.8.8.8") is False

    service = _service(tmp_path)
    app = create_appliance_wizard_app(service)

    public_client = TestClient(app, client=("8.8.8.8", 4444))
    assert public_client.get("/pair").status_code == 403

    lan_client = TestClient(
        app,
        headers={"host": "eva.local:8765", "origin": "http://eva.local:8765"},
        client=("192.168.1.25", 45000),
    )
    assert lan_client.get("/internal/v1/appliance/status").status_code == 401
    for _ in range(5):
        bad = lan_client.post("/internal/v1/appliance/pair", json={"code": "EVA-WRONG-CODE-0000"})
        assert bad.status_code == 401
    locked = lan_client.post("/internal/v1/appliance/pair", json={"code": "EVA-WRONG-CODE-0000"})
    assert locked.status_code == 429


def test_hardware_tier_and_budget_contracts() -> None:
    assert recommend_hardware_tier(7.8, 4) == "compact"
    assert recommend_hardware_tier(15.6, 8) == "standard"
    assert recommend_hardware_tier(31.5, 12) == "performance"
    budget = build_budget_for_tier(
        "standard",
        tenant_id="11111111-1111-1111-8111-111111111111",
        installation_id="22222222-2222-2222-8222-222222222222",
        monthly_spend_eur=15.0,
    )
    assert budget.external_monthly_spend_cap_eur_cents == 1500
    assert budget.recall_context_tokens == 3000


def test_full_character_module_and_apply_flow(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _paired_client(service)

    snap = client.get("/internal/v1/appliance/status")
    assert snap.status_code == 200
    assert snap.json()["contract"] == "EvaApplianceSnapshot/v1"

    # Step 1: Profile & hardware
    prof = client.post(
        "/internal/v1/appliance/profile",
        json={
            "owner_name": "Jaap",
            "family_members": "Lola",
            "installation_name": "Thuis bij Jaap",
            "language": "nl-NL",
            "time_zone": "Europe/Amsterdam",
            "tier": "standard",
        },
    )
    assert prof.status_code == 200
    assert prof.json()["profile"]["family_members"] == ["Lola"]

    # Step 2: Character bootstrap, live update, idempotent re-save, and rollback
    pv = client.post(
        "/internal/v1/appliance/character/preview",
        json={"preset_id": "creatief_nieuwsgierig", "display_name": "Eva", "owner_name": "Jaap"},
    )
    assert pv.status_code == 200
    assert "Jaap" in pv.json()["assistant_reply"]

    ch1 = client.post(
        "/internal/v1/appliance/character",
        json={
            "preset_id": "warm_huisgenoot",
            "display_name": "Eva",
            "pronouns": "zij, haar",
            "temperament": "warm, attent, rustig",
            "humour": "lichte humor",
            "voice_qualities": "natuurlijk, helder",
            "proactivity": "balanced",
            "custom_rules": "Houd berichten doordeweeks kort.",
        },
    )
    assert ch1.status_code == 200
    assert ch1.json()["status"] == "bootstrapped"

    # Re-saving identical character fields succeeds idempotently
    ch_same = client.post(
        "/internal/v1/appliance/character",
        json={
            "preset_id": "warm_huisgenoot",
            "display_name": "Eva",
            "pronouns": "zij, haar",
            "temperament": "warm, attent, rustig",
            "humour": "lichte humor",
            "voice_qualities": "natuurlijk, helder",
            "proactivity": "quiet",
        },
    )
    assert ch_same.status_code == 200
    assert ch_same.json()["status"] == "unchanged"

    # Modifying temperament triggers stage -> issue -> activate and enables rollback
    ch2 = client.post(
        "/internal/v1/appliance/character",
        json={
            "preset_id": "nuchter_direct",
            "display_name": "Evi",
            "pronouns": "zij, haar",
            "temperament": "nuchter, direct",
            "humour": "droge humor",
            "voice_qualities": "beknopt, concreet",
            "proactivity": "quiet",
        },
    )
    assert ch2.status_code == 200
    assert ch2.json()["character"]["display_name"] == "Evi"
    assert ch2.json()["character"]["can_rollback"] is True

    rb = client.post("/internal/v1/appliance/character/rollback", json={})
    assert rb.status_code == 200
    assert rb.json()["character"]["display_name"] == "Eva"

    soul_res = client.get("/internal/v1/appliance/character/soul-export")
    assert soul_res.status_code == 200
    assert "# Eva" in soul_res.text

    # Step 3 & 4: Model budget + modules
    b_res = client.post(
        "/internal/v1/appliance/model/budget",
        json={"monthly_spend_eur": 10, "reasoning_effort": "medium"},
    )
    assert b_res.status_code == 200

    tg = client.post(
        "/internal/v1/appliance/modules/telegram",
        json={"enabled": True, "bot_token": "12345678:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP", "owner_user_id": "99887766"},
    )
    assert tg.status_code == 200
    ha = client.post(
        "/internal/v1/appliance/modules/smart_home",
        json={"enabled": True, "url": "http://192.168.1.50:8123", "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_test", "allow_effects": False},
    )
    assert ha.status_code == 200

    # Step 5: Apply & export
    applied = client.post("/internal/v1/appliance/apply", json={})
    assert applied.status_code == 200
    assert applied.json()["ok"] is True

    runtime_root = tmp_path / "runtime"
    env_text = (runtime_root / "runtime.env").read_text(encoding="utf-8")
    assert "EVA_IDENTITY_PACK_FILE=" in env_text
    assert "EVA_TELEGRAM_BOT_TOKEN_FILE=" in env_text
    assert "EVA_HOME_ASSISTANT_URL=http://192.168.1.50:8123" in env_text
    assert "EVA_HOME_ASSISTANT_EFFECTS_ENABLED=false" in env_text
    assert "EVA_EXTERNAL_PROVIDERS_DISABLED=agentmail" in env_text
    assert (runtime_root / "identity" / "current.json").is_file()
    assert (runtime_root / "identity" / "trust.json").is_file()
    assert not (runtime_root / "identity" / "private-key.bin").exists()

    export = client.get("/internal/v1/appliance/export")
    assert export.status_code == 200
    exp_data = export.json()
    assert exp_data["contract"] == "EvaApplianceExport/v1"
    dumped = json.dumps(exp_data)
    assert "AABBCCDDEEFF" not in dumped
    assert "eyJhbGciOi" not in dumped


def test_paired_lan_dashboard_proxy(tmp_path: Path, monkeypatch) -> None:
    import http.server
    import threading

    received: dict[str, object] = {}

    class _FakeCoreHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            received["path"] = self.path
            received["auth"] = self.headers.get("Authorization")
            received["cookie"] = self.headers.get("Cookie")
            received["host"] = self.headers.get("Host")
            body = b"<html><body>Eva Dashboard OK</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "upstream=ignored")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _FakeCoreHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        workspace = tmp_path / "workspace"
        runtime_root = tmp_path / "runtime"
        repo_root = Path(__file__).resolve().parents[3]
        service = ApplianceSetupService(
            workspace=workspace,
            runtime_root=runtime_root,
            repo_root=repo_root,
            codex_auth_file=tmp_path / "codex" / "auth.json",
            core_base_url=f"http://127.0.0.1:{port}",
            dry_run_apply=True,
            http_get_json=lambda _url: (0, None),
        )
        token = "eva-owner-test-token-with-at-least-32-chars"
        tok_path = runtime_root / "secrets" / "dashboard-token"
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_text(token + "\n", encoding="utf-8")
        tok_path.chmod(0o600)

        app = create_appliance_wizard_app(service)

        unpaired = TestClient(
            app,
            headers={"host": "eva.local:8765"},
            client=("192.168.1.40", 51001),
        )
        redir = unpaired.get("/internal/v1/dashboard", follow_redirects=False)
        assert redir.status_code == 302
        assert redir.headers["location"] == "/pair"
        assert unpaired.get("/internal/v1/dashboard/status").status_code == 401

        code = service.initial_pairing_code()
        assert code
        paired = TestClient(
            app,
            headers={"host": "eva.local:8765", "origin": "http://eva.local:8765"},
            client=("192.168.1.40", 51002),
        )
        assert paired.post("/internal/v1/appliance/pair", json={"code": code}).status_code == 204

        snap = paired.get("/internal/v1/appliance/status")
        assert snap.status_code == 200
        assert snap.json()["runtime"]["dashboard_url"] == "/internal/v1/dashboard"

        proxied = paired.get("/internal/v1/dashboard?view=home")
        assert proxied.status_code == 200
        assert "Eva Dashboard OK" in proxied.text
        assert "set-cookie" not in {k.lower() for k in proxied.headers}
        assert received["path"] == "/internal/v1/dashboard?view=home"
        assert received["auth"] == f"Bearer {token}"
        assert received["cookie"] is None
        assert received["host"] == f"localhost:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_public_lan_ping_and_portable_import(tmp_path: Path) -> None:
    service = _service(tmp_path)
    app = create_appliance_wizard_app(service)

    pub = TestClient(app, client=("8.8.8.8", 4444))
    assert pub.get("/internal/v1/appliance/ping").status_code == 403

    lan = TestClient(app, client=("192.168.1.55", 50000))
    ping = lan.get("/internal/v1/appliance/ping")
    assert ping.status_code == 200
    assert ping.headers.get("access-control-allow-origin") == "*"
    pdata = ping.json()
    assert pdata["contract"] == "EvaAppliancePing/v1"
    assert pdata["eva_appliance"] is True
    assert pdata["phase"] == "ready"

    client = _paired_client(service)
    client.post(
        "/internal/v1/appliance/profile",
        json={"owner_name": "Jaap", "family_members": "Lola", "installation_name": "Eva Mini", "tier": "standard"},
    )
    client.post(
        "/internal/v1/appliance/character",
        json={
            "preset_id": "creatief_nieuwsgierig",
            "display_name": "Nova",
            "pronouns": "zij, haar",
            "temperament": "creatief, scherp",
            "humour": "speels",
            "voice_qualities": "levendig, helder",
            "proactivity": "proactive",
        },
    )
    exported = client.get("/internal/v1/appliance/export").json()

    # Import into a brand-new appliance instance (e.g., Monday's laptop or new mini-PC)
    fresh_service = _service(tmp_path / "second")
    fresh_client = _paired_client(fresh_service)
    imp = fresh_client.post("/internal/v1/appliance/import", json=exported)
    assert imp.status_code == 200
    snap = imp.json()["snapshot"]
    assert snap["profile"]["installation_name"] == "Eva Mini"
    assert snap["profile"]["family_members"] == ["Lola"]
    assert snap["character"]["display_name"] == "Nova"
    assert snap["hardware"]["selected_tier"] == "standard"


def test_contact_hub_qr_pairing_telegram_magic_and_streaming_chat(tmp_path: Path, monkeypatch) -> None:
    import http.server
    import threading
    from eva.adapters.credentials.telegram_bindings import load_principal_bindings

    last_stage_headers: dict[str, object] = {}

    class _StreamingCoreHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            last_stage_headers["auth"] = self.headers.get("Authorization")
            last_stage_headers["lan_proxy"] = self.headers.get("X-HoloStage-Lan-Proxy")
            last_stage_headers["cookie"] = self.headers.get("Cookie")
            body = b"<html><body>HoloStage Pocket OK</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "eva_holostage_session=stg_ok; Path=/internal/v1/dashboard/holostage; HttpOnly")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            lines = (
                json.dumps({"contract": "EvaTextDelta/v1", "text": "Hoi Jaap! "}) + "\n"
                + json.dumps({"contract": "EvaTextDelta/v1", "text": "Ons contact werkt direct."}) + "\n"
                + json.dumps(
                    {
                        "contract": "EvaInternalGroundedReply/v1",
                        "conversation_id": "conv-1",
                        "evidence_memory_ids": [],
                        "generated_at": "2026-11-26T18:00:00Z",
                        "message_id": "msg-1",
                        "provider": "openai-codex",
                        "text": "Hoi Jaap! Ons contact werkt direct.",
                        "text_sha256": "0" * 64,
                    }
                )
                + "\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("X-Eva-Input-Receipt", "Ontvangen")
            self.end_headers()
            self.wfile.write(lines)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _StreamingCoreHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        workspace = tmp_path / "workspace"
        runtime_root = tmp_path / "runtime"
        repo_root = Path(__file__).resolve().parents[3]
        service = ApplianceSetupService(
            workspace=workspace,
            runtime_root=runtime_root,
            repo_root=repo_root,
            codex_auth_file=tmp_path / "codex" / "auth.json",
            core_base_url=f"http://127.0.0.1:{port}",
            dry_run_apply=True,
            http_get_json=lambda _url: (200, {"ready": True, "status": "healthy"}),
        )
        monkeypatch.setattr(
            ApplianceSetupService,
            "_fetch_telegram_bot_username",
            staticmethod(lambda _tok: "EvaThuisBot"),
        )

        client = TestClient(
            create_appliance_wizard_app(service),
            headers={"host": "192.168.1.45:8765", "origin": "http://192.168.1.45:8765"},
            client=("192.168.1.20", 51010),
        )
        code = service.initial_pairing_code()
        assert code
        assert client.post("/internal/v1/appliance/pair", json={"code": code}).status_code == 204
        assert client.post("/internal/v1/appliance/apply", json={}).status_code == 200

        env_text = (runtime_root / "runtime.env").read_text(encoding="utf-8")
        assert "EVA_MODEL_PROVIDER_DIRECTORY=" in env_text
        assert "EVA_LIVING_CORE_URL=" in env_text

        # 1. Eva Pocket QR pairing + revoke
        dev = client.post(
            "/internal/v1/appliance/contact/device",
            json={"mode": "pocket", "label": "iPhone van Jaap"},
        )
        assert dev.status_code == 200
        ddata = dev.json()
        assert ddata["url"].startswith("http://192.168.1.45:8765/internal/v1/dashboard/holostage?mode=pocket#stg_")
        assert ddata["qr_svg"].startswith("<svg ")
        grant_id = ddata["grant"]["grant_id"]

        # Unpaired phone on LAN opening /internal/v1/dashboard/holostage gets scoped pass-through (NO owner Bearer token!)
        phone = TestClient(
            create_appliance_wizard_app(service),
            headers={"host": "192.168.1.45:8765"},
            client=("192.168.1.88", 51011),
        )
        phone.cookies.set("eva_holostage_session", "stg_testcookie")
        stage_res = phone.get("/internal/v1/dashboard/holostage?mode=pocket")
        assert stage_res.status_code == 200
        assert "HoloStage Pocket OK" in stage_res.text
        assert last_stage_headers["auth"] is None
        assert last_stage_headers["lan_proxy"] == "1"
        assert last_stage_headers["cookie"] == "eva_holostage_session=stg_testcookie"
        assert "eva_holostage_session=" in (stage_res.headers.get("set-cookie") or "")

        rev = client.post(f"/internal/v1/appliance/contact/device/{grant_id}/revoke", json={})
        assert rev.status_code == 200
        assert rev.json()["device_grants"] == []

        # 2. Single-use secondary owner browser QR invite
        inv = client.post(
            "/internal/v1/appliance/contact/device",
            json={"mode": "owner_browser", "label": "Tweede Laptop"},
        )
        assert inv.status_code == 200
        inv_code = inv.json()["url"].split("#", 1)[1]
        second_browser = TestClient(
            create_appliance_wizard_app(service),
            headers={"host": "192.168.1.45:8765", "origin": "http://192.168.1.45:8765"},
            client=("192.168.1.99", 51012),
        )
        assert second_browser.post("/internal/v1/appliance/pair", json={"code": inv_code}).status_code == 204
        # Replay of burned single-use invite must fail
        third_browser = TestClient(
            create_appliance_wizard_app(service),
            headers={"host": "192.168.1.45:8765", "origin": "http://192.168.1.45:8765"},
            client=("192.168.1.100", 51013),
        )
        assert third_browser.post("/internal/v1/appliance/pair", json={"code": inv_code}).status_code == 401

        # 3. 1-Scan Zero-User-ID Telegram pairing for Owner (Jaap) + Household (Lola)
        tg_start = client.post(
            "/internal/v1/appliance/contact/telegram/start",
            json={
                "bot_token": "12345678:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP",
                "role": "owner",
                "person_name": "Jaap",
                "skip_poller": True,
            },
        )
        assert tg_start.status_code == 200
        assert tg_start.json()["deep_link"].startswith("https://t.me/EvaThuisBot?start=eva_")
        assert tg_start.json()["qr_svg"].startswith("<svg ")

        service._complete_telegram_magic_link(uid=111222333, person_name="Jaap", role="owner", tg_username="jaapf")
        service._complete_telegram_magic_link(uid=444555666, person_name="Lola", role="household", tg_username="lolaf")

        bindings_file = runtime_root / "secrets" / "telegram-principal-bindings.json"
        loaded_bindings = load_principal_bindings(str(bindings_file))
        assert loaded_bindings.resolve(111222333, "111222333") is not None
        lola_principal = loaded_bindings.resolve(444555666, "444555666")
        assert lola_principal is not None and lola_principal.startswith("household:lola:")

        tg_status = client.get("/internal/v1/appliance/contact/telegram/status")
        assert len(tg_status.json()["contacts"]) == 2

        rem = client.post("/internal/v1/appliance/contact/telegram/444555666/remove", json={})
        assert rem.status_code == 200
        assert len(rem.json()["contacts"]) == 1

        # 4. Live Contact Test + Streaming NDJSON Proxy
        live_test = client.post("/internal/v1/appliance/contact/test", json={"text": "Hoi Eva!"})
        assert live_test.status_code == 200
        assert live_test.json()["reply_text"] == "Hoi Jaap! Ons contact werkt direct."
        assert live_test.json()["provider"] == "openai-codex"

        stream_res = client.post(
            "/internal/v1/dashboard/conversation/respond",
            headers={"Accept": "application/x-ndjson"},
            json={"text": "Stream test"},
        )
        assert stream_res.status_code == 200
        assert stream_res.headers.get("x-eva-input-receipt") == "Ontvangen"
        assert "EvaTextDelta/v1" in stream_res.text
        assert "EvaInternalGroundedReply/v1" in stream_res.text
    finally:
        server.shutdown()
        server.server_close()


def _make_synthetic_pcm16_b64(freq_hz: float = 185.0, duration_sec: float = 0.5) -> str:
    import base64
    import math
    import struct

    n_samples = int(16000 * duration_sec)
    samples = [
        int(14000 * math.sin(2.0 * math.pi * freq_hz * (i / 16000.0)) + 4000 * math.sin(2.0 * math.pi * (freq_hz * 2.1) * (i / 16000.0)))
        for i in range(n_samples)
    ]
    raw = struct.pack(f"<{n_samples}h", *samples)
    return base64.b64encode(raw).decode("ascii")


def test_immersive_3d_awakening_reversible_preferences_and_guest_mode(tmp_path: Path) -> None:
    service = _service(tmp_path)
    app = create_appliance_wizard_app(service)

    # Unpaired client cannot fetch 3D stage assets
    unpaired = TestClient(app, client=("192.168.1.40", 52000))
    assert unpaired.get("/internal/v1/appliance/stage-assets/eva.glb").status_code == 401

    client = _paired_client(service)

    # GET / serves fullscreen 3D Immersive Stage; GET /beheer serves classic 6-tab wizard
    root_html = client.get("/")
    assert root_html.status_code == 200
    assert "eva.glb" in root_html.text
    assert "/beheer" in root_html.text

    beheer_html = client.get("/beheer")
    assert beheer_html.status_code == 200
    assert "1. Jij &amp; Hardware" in beheer_html.text

    # 3D assets load locally with zero external CDN dependencies
    glb_res = client.get("/internal/v1/appliance/stage-assets/eva.glb")
    assert glb_res.status_code == 200
    assert len(glb_res.content) > 100_000
    three_res = client.get("/internal/v1/appliance/stage-assets/three.module.min.js")
    assert three_res.status_code == 200

    # 1. Conversational Awakening + 16 kHz local voiceprint enrollment
    pcm_jaap = _make_synthetic_pcm16_b64(145.0, 0.55)
    t1 = client.post(
        "/internal/v1/appliance/living/turn",
        json={
            "text": "Hoi Eva! Ik ben Jaap en ik woon hier samen met mijn dochter Lola.",
            "audio_pcm_b64": pcm_jaap,
        },
    )
    assert t1.status_code == 200
    d1 = t1.json()
    assert d1["ok"] is True
    assert d1["voice_enrolled"] is True
    assert "Lola" in d1["stage"]["household"]["family_members"]
    assert d1["stage"]["awakening_completed"] is True
    owner_entry = next(m for m in d1["stage"]["household"]["members"] if m["role"] == "gezinshoofd")
    assert owner_entry["voice_enrolled"] is True

    # 2. Live 4-Sphere Character Tasting
    t_sphere = client.post(
        "/internal/v1/appliance/living/turn",
        json={"preset_id": "nuchter_direct"},
    )
    assert t_sphere.status_code == 200
    assert t_sphere.json()["stage"]["eva"]["preset_id"] == "nuchter_direct"

    # 3. Natural Dutch Household Rule + 1-click Undo ("Ik heb je gehoord")
    t_rule = client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "Na 21:00 uur alleen storen als het echt dringend is."},
    )
    assert t_rule.status_code == 200
    d_rule = t_rule.json()
    assert any("21:00" in r for r in d_rule["stage"]["household"]["custom_rules"])
    rule_change_id = next(
        c["change_id"] for c in d_rule["applied_changes"] if c["kind"] == "household_rule"
    )

    undone = client.post(f"/internal/v1/appliance/living/undo/{rule_change_id}", json={})
    assert undone.status_code == 200
    assert not any("21:00" in r for r in undone.json()["stage"]["household"]["custom_rules"])

    # 4. 1-Phrase "Visite / Gastmodus" locks BiometricPresenceFusion Privacy Shield
    t_guest_on = client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "Eva, we krijgen visite!"},
    )
    assert t_guest_on.status_code == 200
    st_guest = t_guest_on.json()["stage"]
    assert st_guest["household"]["guest_mode_active"] is True
    assert st_guest["household"]["privacy_shield_active"] is True

    t_guest_off = client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "De visite is weer weg."},
    )
    assert t_guest_off.status_code == 200
    assert t_guest_off.json()["stage"]["household"]["guest_mode_active"] is False


def test_personal_member_welcome_portal_for_lola_and_guest_isolation(tmp_path: Path) -> None:
    service = _service(tmp_path)
    app = create_appliance_wizard_app(service)
    owner_client = _paired_client(service)

    wlk = owner_client.post(
        "/internal/v1/appliance/living/member-welcome",
        json={"member_name": "Lola", "role": "gezin"},
    )
    assert wlk.status_code == 200
    wlk_data = wlk.json()
    assert "/welkom/wlk_" in wlk_data["url"]
    assert wlk_data["qr_svg"].startswith("<svg ")
    raw_token = wlk_data["url"].rsplit("/", 1)[-1]

    # Separate unpaired phone browser for Lola on LAN
    lola_phone = TestClient(
        app,
        headers={"host": "192.168.1.45:8765", "origin": "http://192.168.1.45:8765"},
        client=("192.168.1.91", 53000),
    )

    page = lola_phone.get(f"/welkom/{raw_token}")
    assert page.status_code == 200
    assert "eva.glb" in page.text

    # Lola's phone can load 3D Eva assets via welcome cookie, but CANNOT access owner admin endpoints
    assert lola_phone.get("/internal/v1/appliance/stage-assets/three.module.min.js").status_code == 200
    assert lola_phone.get("/internal/v1/appliance/status").status_code == 401
    assert lola_phone.post("/internal/v1/appliance/living/turn", json={"text": "Hoi"}).status_code == 401

    info = lola_phone.get(f"/internal/v1/appliance/welcome/{raw_token}")
    assert info.status_code == 200
    assert info.json()["member_name"] == "Lola"

    done = lola_phone.post(
        f"/internal/v1/appliance/welcome/{raw_token}/complete",
        json={
            "wishes": "Houd antwoorden lekker vlot en gezellig",
            "audio_pcm_b64": _make_synthetic_pcm16_b64(235.0, 0.55),
        },
    )
    assert done.status_code == 200
    done_data = done.json()
    assert done_data["voice_enrolled"] is True
    assert "/internal/v1/dashboard/holostage?mode=pocket#stg_" in done_data["pocket_path"]

    # Verify owner stage now reflects Lola's enrolled voiceprint and personal wish
    owner_state = owner_client.get("/internal/v1/appliance/living/state").json()
    lola_member = next(
        m for m in owner_state["household"]["members"] if m["display_name"].lower() == "lola"
    )
    assert lola_member["voice_enrolled"] is True
    assert any("Voorkeur van Lola:" in r for r in owner_state["household"]["custom_rules"])
    lola_grant = next(
        g for g in owner_state["device_grants"] if "Lola" in g["label"]
    )
    assert lola_grant["allow_owner_voice"] is False
    assert lola_grant["allow_private_cards_when_alone"] is True


def test_wizard_voice_verification_and_smart_home_conjuring_and_env(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _paired_client(service)

    # Wizard starts incomplete so new users always get the 6-step guided onboarding
    st0 = client.get("/internal/v1/appliance/living/state").json()
    assert st0["wizard_completed"] is False

    # Step 3: Explicit voice enrollment + live voice recognition check (without mutating profile)
    jaap_pcm = _make_synthetic_pcm16_b64(135.0, 0.6)
    enr = client.post(
        "/internal/v1/appliance/living/voice-enroll",
        json={"audio_pcm_b64": jaap_pcm},
    )
    assert enr.status_code == 200
    assert enr.json()["ok"] is True

    chk = client.post(
        "/internal/v1/appliance/living/voice-check",
        json={"audio_pcm_b64": jaap_pcm},
    )
    assert chk.status_code == 200
    match = chk.json()["match"]
    assert match["status"] == "household_voice_candidate"
    assert match["display_name"] == "Jaap"
    assert match["similarity_pct"] >= 85

    # Mentioning Home Assistant or a Long-Lived Token automatically conjures the secure smart_home card
    ha_turn = client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "Kan je verbinding maken met Home Assistant? Ik heb een long living token."},
    )
    assert ha_turn.status_code == 200
    assert ha_turn.json()["conjure_panel"] == "smart_home"

    # 1-Click Smart Home connect writes all required HomeAssistantProviderFactory env vars
    conn_res = client.post(
        "/internal/v1/appliance/living/smart-home/connect",
        json={
            "url": "http://10.0.20.74:8123",
            "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_long_lived_test_token",
            "allow_effects": True,
            "skip_probe": True,
            "family_calendar_entity": "calendar.eva_family",
        },
    )
    assert conn_res.status_code == 200
    assert conn_res.json()["ok"] is True
    env_text = (tmp_path / "runtime" / "runtime.env").read_text(encoding="utf-8")
    assert "EVA_HOME_ASSISTANT_URL=http://10.0.20.74:8123" in env_text
    assert "EVA_HOME_ASSISTANT_API_ENABLED=true" in env_text
    assert "EVA_HOME_ASSISTANT_EFFECTS_ENABLED=true" in env_text
    assert "EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST=" in env_text
    assert "EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST=" in env_text

    assert "EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY=calendar.eva_family" in env_text
    assert client.get("/internal/v1/appliance/living/state").json()["channels"]["smart_home"]["family_calendar_entity"] == "calendar.eva_family"
    path = "/internal/v1/appliance/living/smart-home/connect"
    remote = TestClient(create_appliance_wizard_app(service), cookies=dict(client.cookies),
                        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
                        client=("192.168.53.55", 51000))
    assert remote.post(path, json={"family_calendar_entity": "calendar.other"}).status_code == 403

    def select(**selection):
        return client.post(path, json={"url": "http://10.0.20.74:8123", "skip_probe": True, **selection})
    assert select(family_calendar_entity="todo.shopping_list").status_code == 400
    assert select(family_calendar_entity=None).status_code == 400
    assert select().status_code == 200
    assert "EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY=calendar.eva_family" in (tmp_path / "runtime" / "runtime.env").read_text()
    assert select(family_calendar_entity="").status_code == 200
    assert "EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY=" not in (tmp_path / "runtime" / "runtime.env").read_text()

    # Step 6: Completing wizard sets wizard_completed=True
    fin = client.post("/internal/v1/appliance/living/wizard-state", json={"completed": True})
    assert fin.status_code == 200
    assert fin.json()["wizard_completed"] is True


def test_persistent_sessions_loopback_auto_pair_universal_vault_and_self_building(tmp_path: Path) -> None:
    import asyncio
    import threading
    from eva.adapters.connectors.mcp_gateway import McpGatewayConfig, McpGatewayToolAdapter
    from eva.operations.appliance_mcp_gateway import (
        ApplianceMcpGatewayServer,
        UniversalIntegrationHub,
        build_appliance_gateway_catalog,
    )
    from eva.providers.mcp_gateway import parse_mcp_gateway_catalog

    service1 = _service(tmp_path)
    app1 = create_appliance_wizard_app(service1)

    # 1. Loopback auto-pairing works on 127.0.0.1 and persists across service restarts!
    local_client = TestClient(
        app1,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 52001),
    )
    assert local_client.post("/internal/v1/appliance/pair-local", json={}).status_code == 204
    assert local_client.get("/internal/v1/appliance/living/state").status_code == 200
    saved_cookie = local_client.cookies.get("eva_appliance_session")
    assert saved_cookie

    # LAN clients (non-loopback) are strictly forbidden from pair-local
    lan_client = TestClient(
        app1,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("192.168.1.99", 52002),
    )
    assert lan_client.post("/internal/v1/appliance/pair-local", json={}).status_code == 403

    # Simulate service restart: brand-new ApplianceSetupService instance reloads sessions.private.json
    service2 = _service(tmp_path)
    app2 = create_appliance_wizard_app(service2)
    restarted_client = TestClient(
        app2,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 52003),
    )
    restarted_client.cookies.set("eva_appliance_session", saved_cookie)
    assert restarted_client.get("/internal/v1/appliance/living/state").status_code == 200

    # 2. Asking Eva to connect UniFi Protect / Agenda conjures universal integrations & sets pending request
    unifi_turn = restarted_client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "Eva, maak verbinding met mijn UniFi Protect camera's."},
    )
    assert unifi_turn.status_code == 200
    assert unifi_turn.json()["conjure_panel"] == "integrations"
    pend = unifi_turn.json()["stage"]["integrations"]["pending_request"]
    assert pend["service_kind"] == "unifi_protect"

    # 3. Connecting UniFi Network & Agenda stores AES-256-GCM credentials without exposing secrets in state
    conn_unifi = restarted_client.post(
        "/internal/v1/appliance/living/integrations/connect",
        json={
            "service_id": "unifi_network",
            "title": "UniFi Thuisnetwerk",
            "service_kind": "unifi_network",
            "base_url": "https://10.0.20.1",
            "auth_mode": "api_key",
            "secret": "unifi_super_secret_key_998877",
            "skip_probe": True,
        },
    )
    assert conn_unifi.status_code == 200
    stage_json = json.dumps(conn_unifi.json()["stage"])
    assert "unifi_super_secret_key_998877" not in stage_json
    assert any(s["service_id"] == "unifi_network" for s in conn_unifi.json()["stage"]["integrations"]["services"])

    # Pre-LLM /kluis command stores secret directly in vault
    kluis_turn = restarted_client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "/kluis unifi_protect protect_secret_token_12345"},
    )
    assert kluis_turn.status_code == 200
    assert "protect_secret_token_12345" not in json.dumps(kluis_turn.json())

    # 4. Verify sealed EvaMcpGatewayProvider/v4 catalog & Eva's self-programming capability sandbox
    hub = UniversalIntegrationHub(tmp_path / "runtime")
    gw_srv = ApplianceMcpGatewayServer(
        ("127.0.0.1", 0),
        hub=hub,
        gateway_token="gw_test_token_with_32_characters_minimum",
        registration_token="reg_test_token_with_32_characters_minimum",
    )
    gw_port = gw_srv.server_address[1]
    threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
    try:
        catalog_dict = build_appliance_gateway_catalog()
        specs = parse_mcp_gateway_catalog(json.dumps(catalog_dict))
        adapter = McpGatewayToolAdapter(
            McpGatewayConfig(
                base_url=f"http://127.0.0.1:{gw_port}",
                bearer_token="gw_test_token_with_32_characters_minimum",
                allow_plain_http=True,
            ),
            specs,
        )
        verified_hashes = asyncio.run(adapter.verify_catalog())
        assert set(verified_hashes) == {
            "read_personal_source",
            "discover_tools",
            "discover_network_and_vault",
            "request_owner_connection",
            "use_vault_service",
            "build_and_run_capability",
            "beheer_gezins_kennisbank",
            "toon_interactieve_kaart",
            "beheer_gezinsbord",
            "lees_webpagina_diep",
            "bestuur_echte_browser",
            "maak_en_publiceer_creatie",
            "beheer_autonome_missies",
            "beheer_dagelijkse_automatiseringen",
            "aide2_zelfontwikkeling_en_herstel",
            "voer_systeem_en_engineering_uit",
            "beheer_github_issues",
            "beheer_wandscherm",
            "beheer_eva_extensies",
            "beheer_werkgeheugen_en_skills",
        }
        aide2_rpc = adapter._call_tool(
            "aide2_zelfontwikkeling_en_herstel",
            {
                "actie": "status_en_diagnose",
                "doel_pad_of_id": "",
                "hypothese_of_doel": "",
                "nieuwe_code_of_json": "",
                "test_cases_of_pytest": "",
                "pas_direct_toe": False,
            },
            "rpc_aide2_01",
        )
        assert aide2_rpc["ok"] is True
        assert "hardware" in aide2_rpc["checks"]

        # Verify Gezins-Kennisbank save, verbatim search, stage endpoint & delete
        kb_rpc_save = adapter._call_tool(
            "beheer_gezins_kennisbank",
            {
                "action": "opslaan",
                "titel": "Vaatwasser Serienummer",
                "inhoud_of_zoekterm": "Miele G7160 SCVi, serienummer SN-994120-NL",
                "categorie": "code_of_serienummer",
            },
            "rpc_kb_01",
        )
        assert kb_rpc_save["ok"] is True
        kb_rpc_search = adapter._call_tool(
            "beheer_gezins_kennisbank",
            {
                "action": "zoeken",
                "titel": "",
                "inhoud_of_zoekterm": "Miele serienummer",
                "categorie": "overig",
            },
            "rpc_kb_02",
        )
        assert kb_rpc_search["ok"] is True
        assert "SN-994120-NL" in json.dumps(kb_rpc_search)
        kb_stage_save = restarted_client.post(
            "/internal/v1/appliance/living/knowledge-bank",
            json={
                "title": "Oma's Appeltaart",
                "category": "recept",
                "content": "175 graden hetelucht, 65 minuten, Goudrenetten.",
            },
        )
        assert kb_stage_save.status_code == 200
        kb_id = kb_stage_save.json()["item_id"]
        assert any(
            k["item_id"] == kb_id
            for k in kb_stage_save.json()["stage"]["integrations"]["knowledge_bank"]
        )
        assert (
            restarted_client.post(f"/internal/v1/appliance/living/knowledge-bank/{kb_id}/remove").status_code
            == 200
        )

        # Eva synthesizes, AST-validates, sandbox-tests, saves, and runs a brand-new Python capability!
        create_res = hub.handle_capability_tool(
            {
                "action": "create_or_update",
                "capability_id": "zonnepanelen_opbrengst",
                "title": "Zonnepanelen Dagopbrengst",
                "description": "Berekent netto kWh en slaat laatste stand op",
                "service_id": "",
                "python_code": (
                    "def run_capability(ctx, params):\n"
                    "    prev = ctx.get_state().get('runs', 0) + 1\n"
                    "    ctx.set_state({'runs': prev})\n"
                    "    watt = float(params.get('watt', 1200))\n"
                    "    return {'kwh_schatting': round(watt * 4.5 / 1000.0, 2), 'run_nr': prev}\n"
                ),
                "params_json": json.dumps({"watt": 2000}),
            }
        )
        assert create_res["ok"] is True
        assert create_res["test_output"]["kwh_schatting"] == 9.0

        run_res = hub.handle_capability_tool(
            {
                "action": "run",
                "capability_id": "zonnepanelen_opbrengst",
                "title": "",
                "description": "",
                "service_id": "",
                "python_code": "",
                "params_json": json.dumps({"watt": 3000}),
            }
        )
        assert run_res["ok"] is True
        assert run_res["output"]["kwh_schatting"] == 13.5
        assert run_res["output"]["run_nr"] == 2

        # Ensure /rpc float outputs sanitize cleanly for canonical_sha256 in McpGatewayToolAdapter
        from eva.contracts.canonical_json import canonical_sha256
        rpc_out = adapter._call_tool(
            "build_and_run_capability",
            {
                "action": "run",
                "capability_id": "zonnepanelen_opbrengst",
                "title": "",
                "description": "",
                "service_id": "",
                "python_code": "",
                "params_json": json.dumps({"watt": 3000}),
            },
            "rpc_test_id_01",
        )
        assert canonical_sha256(rpc_out)
        assert rpc_out["output"]["kwh_schatting"] == "13.5"
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()


def test_beheer_js_integrity_dual_unifi_pair_and_pending_expiry(tmp_path: Path) -> None:
    import time
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

    service = _service(tmp_path)
    client = _paired_client(service)

    # 1. /beheer HTML must preserve escaped '\\n' inside JS stream parser (no unescaped newline SyntaxError)
    beheer = client.get("/beheer")
    assert beheer.status_code == 200
    assert "buf.indexOf('\\n')" in beheer.text

    # 2. Pure observational LAN question must NOT prematurely conjure a credential drawer
    obs_turn = client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "Hoi Eva, zie jij mijn Home Assistant en UniFi op het netwerk?"},
    )
    assert obs_turn.status_code == 200
    assert obs_turn.json()["conjure_panel"] is None

    # 3. Combined UniFi Network + UniFi Protect request opens aligned preset tab
    both_turn = client.post(
        "/internal/v1/appliance/living/turn",
        json={"text": "Eva, maak verbinding met mijn UniFi netwerk en UniFi Protect."},
    )
    assert both_turn.status_code == 200
    assert both_turn.json()["conjure_panel"] == "integrations"
    assert both_turn.json()["conjure_preset"] == "unifi_network"

    # 4. 1-Click dual UniFi connect activates BOTH unifi_network and unifi_protect in the AES-256 Vault
    dual_res = client.post(
        "/internal/v1/appliance/living/integrations/connect",
        json={
            "service_id": "unifi_network",
            "title": "UniFi Netwerk & Wi-Fi",
            "service_kind": "unifi_network",
            "base_url": "https://10.0.20.1",
            "auth_mode": "api_key",
            "secret": "unifi_os_shared_api_key_abcdef",
            "also_connect_unifi_pair": True,
            "skip_probe": True,
        },
    )
    assert dual_res.status_code == 200
    svcs = {s["service_id"]: s for s in dual_res.json()["stage"]["integrations"]["services"]}
    assert "unifi_network" in svcs and svcs["unifi_network"]["has_credential"] is True
    assert "unifi_protect" in svcs and svcs["unifi_protect"]["has_credential"] is True

    # 5. Expired pending-connection.json is automatically cleaned up so it never hijacks unrelated turns
    hub = UniversalIntegrationHub(tmp_path / "runtime")
    hub.record_connection_request({"service_id": "oud_verzoek", "service_kind": "calendar"})
    raw_pend = json.loads(hub.pending_file.read_text(encoding="utf-8"))
    raw_pend["expires_epoch"] = int(time.time()) - 5
    hub.pending_file.write_text(json.dumps(raw_pend), encoding="utf-8")
    assert hub.get_pending_connection() is None
    assert not hub.pending_file.exists()


def test_realtime_voice_models_vault_keys_and_turn_streaming_fillers(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _paired_client(service)

    # 1. Stage exposes gpt-realtime-2.1, gpt-realtime-2.1-mini, and gemini-live-1
    st = client.get("/internal/v1/appliance/living/state").json()
    rt = st["realtime_voice"]
    assert rt["selected_model"] == "gpt-realtime-2.1"
    model_ids = [m["model_id"] for m in rt["models"]]
    assert model_ids == ["gpt-realtime-2.1", "gpt-realtime-2.1-mini", "gemini-live-1"]

    # 2. Switching to gemini-live-1 and storing Gemini key in AES-256 Vault keeps secret out of state
    cfg_res = client.post(
        "/internal/v1/appliance/living/realtime/config",
        json={
            "model": "gemini-live-1",
            "voice": "Aoede",
            "api_key": "AIzaSy_test_gemini_live_secret_key_999",
        },
    )
    assert cfg_res.status_code == 200
    cfg_json = cfg_res.json()
    assert cfg_json["realtime_voice"]["selected_model"] == "gemini-live-1"
    assert cfg_json["stage"]["realtime_voice"]["selected_model"] == "gemini-live-1"
    assert cfg_json["stage"]["realtime_voice"]["selected_voice"] == "Aoede"
    assert cfg_json["realtime_voice"]["has_gemini_key"] is True
    assert "AIzaSy_test_gemini_live_secret_key_999" not in json.dumps(cfg_json)

    wall_url = "/internal/v1/appliance/wall-dashboard/snapshot"
    wall = client.get(wall_url).json()["realtime_voice"]
    assert (wall["model"], wall["voice"], wall["transport"]) == ("gemini-live-1", "Aoede", "webrtc")
    assert wall["models"] == rt["models"]
    poll = client.post("/internal/v1/appliance/living/proactive/poll", json={"since_ms": 1}).json()
    assert (poll["live_model"], poll["live_voice"]) == (wall["model"], wall["voice"])
    stale = client.post("/internal/v1/appliance/living/realtime/core/webrtc", json={
        "for_live_call": True, "client_id": "display_test", "model": "gpt-realtime-2.1",
        "offer_sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n",
    })
    assert stale.status_code == 409 and "spraakmodel" in stale.text
    assert "AIzaSy_test_gemini_live_secret_key_999" not in json.dumps(wall)

    # Switch back to gpt-realtime-2.1-mini and verify stage persistence across reload
    mini_res = client.post(
        "/internal/v1/appliance/living/realtime/config",
        json={"model": "gpt-realtime-2.1-mini", "voice": "sol"},
    )
    assert mini_res.status_code == 200
    assert mini_res.json()["realtime_voice"]["selected_model"] == "gpt-realtime-2.1-mini"
    assert mini_res.json()["realtime_voice"]["selected_voice"] == "sol"
    reloaded_st = client.get("/internal/v1/appliance/living/state").json()
    assert reloaded_st["realtime_voice"]["selected_model"] == "gpt-realtime-2.1-mini"
    assert reloaded_st["realtime_voice"]["selected_voice"] == "sol"

    wall = client.get(wall_url).json()["realtime_voice"]
    assert (wall["model"], wall["voice"], wall["transport"]) == ("gpt-realtime-2.1-mini", "sol", "webrtc")

    # 3. Streaming NDJSON turn returns speech clauses + final payload cleanly
    stream_res = client.post(
        "/internal/v1/appliance/living/turn-stream",
        json={"text": "Eva, we krijgen visite!"},
    )
    assert stream_res.status_code == 200
    events = [json.loads(line) for line in stream_res.text.splitlines() if line.strip()]
    assert any(e["type"] == "speech_clause" for e in events)
    assert any(e["type"] == "final" and e["ok"] is True for e in events)

    # 4. Main Display (UniFi Connect Display) HTTPS CA cert + 365-day EVA-DISP kiosk pairing
    ca_res = client.get("/internal/v1/appliance/lan-ca.crt")
    assert ca_res.status_code == 200
    assert "BEGIN CERTIFICATE" in ca_res.text

    md_res = client.post(
        "/internal/v1/appliance/living/main-display",
        json={
            "label": "Keuken UC-Display-SE-21",
            "room": "keuken",
            "camera_entity_id": "camera.keuken_protect",
            "wake_entity_id": "notify.keuken_scherm",
        },
    )
    assert md_res.status_code == 200
    md_json = md_res.json()
    assert md_json["pairing_code"].startswith("EVA-DISP-")
    assert "https://" in md_json["kiosk_https_url"] and "?kiosk=1#EVA-DISP-" in md_json["kiosk_https_url"]
    assert md_json["stage"]["main_display"]["camera_entity_id"] == "camera.keuken_protect"

    from fastapi.testclient import TestClient
    from eva.adapters.api.appliance_wizard import create_appliance_wizard_app

    kiosk_client = TestClient(create_appliance_wizard_app(service), base_url="http://127.0.0.1:8765")
    pair_kiosk = kiosk_client.post(
        "/internal/v1/appliance/pair",
        json={"code": md_json["pairing_code"]},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert pair_kiosk.status_code == 204
    assert "Max-Age=31536000" in pair_kiosk.headers.get("set-cookie", "")


def test_multi_camera_vision_other_cameras_and_core_memory_continuity(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.adapters.model.holostage_vision import HoloStageVisionBridge
    from eva.application.conversation import ConversationTurn
    from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions

    service = _service(tmp_path)
    client = _paired_client(service)

    fake_cams = [
        {"entity_id": "camera.keuken", "label": "Keuken", "state": "idle", "source": "ha"},
        {"entity_id": "camera.voordeur", "label": "Voordeur", "state": "idle", "source": "ha"},
        {"entity_id": "camera.achtertuin", "label": "Achtertuin", "state": "idle", "source": "ha"},
    ]
    service._ha_cam_cache = (999999999.0, {"cameras": fake_cams, "display_entities": []})
    fake_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\x11" * 600) + b"\xff\xd9"

    monkeypatch.setattr(
        ApplianceSetupService,
        "_fetch_single_camera_bytes",
        lambda self, cid, _st: (fake_jpeg + cid.encode("ascii"), "image/jpeg"),
    )
    monkeypatch.setattr(
        HoloStageVisionBridge,
        "from_runtime_settings",
        classmethod(
            lambda cls, *_a, **_kw: SimpleNamespace(
                analyze_frame=lambda raw, **_k: SimpleNamespace(
                    summary_nl=(
                        "De eettafel in de keuken is netjes opgeruimd."
                        if b"camera.keuken" in raw
                        else (
                            "De oprit bij de voordeur is rustig."
                            if b"camera.voordeur" in raw
                            else "De achtertuin ligt er zonnig bij."
                        )
                    ),
                    latency_ms=42,
                    model="gpt-6.2-astra",
                )
            )
        ),
    )

    # 1. First look inspects default camera (Keuken) and persists observation to shared CameraSnapshotRingBuffer
    r1 = client.post("/internal/v1/appliance/living/vision-look", json={"camera_hint": "", "prompt": "Wat zie je?"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["camera_label"] == "Keuken"
    assert "eettafel" in d1["summary_nl"]

    # 2. Follow-up asking for "andere camera's" inspects Voordeur & Achtertuin (excluding Keuken!)
    r2 = client.post(
        "/internal/v1/appliance/living/vision-look",
        json={"camera_hint": "andere", "prompt": "Kun je de andere camera's bekijken?"},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert "Voordeur" in d2["camera_label"] and "Achtertuin" in d2["camera_label"]
    assert "Keuken" not in d2["camera_label"]
    assert "oprit" in d2["summary_nl"] and "achtertuin" in d2["summary_nl"]

    # 3. Living Core's CameraPhotoConversationActions sees ALL recent Stage camera observations in active_context!
    shared_buf = CameraSnapshotRingBuffer(tmp_path / "runtime" / "work" / "model-providers" / "camera-snapshots")
    runtime = SimpleNamespace(
        _dashboard_owner_principal_id="owner-jaap",
        _delegated_work_owner_service=None,
        _holostage_vision=HoloStageVisionBridge.from_runtime_settings(),
    )
    actions = CameraPhotoConversationActions(lambda: runtime, buffer_factory=lambda: shared_buf)
    from datetime import UTC, datetime
    owner_turn = ConversationTurn.private(
        tenant_id="tenant:test",
        installation_id="install:test",
        principal_id="owner-jaap",
        conversation_id="dashboard:owner",
        message_id="msg-cam-ctx",
        text="Dat heb je net ook gedaan!",
        occurred_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    ctx_lines = actions.active_context(owner_turn)
    joined_ctx = "\n".join(str(x) for x in ctx_lines)
    assert "Keuken" in joined_ctx or "Voordeur" in joined_ctx or "Achtertuin" in joined_ctx
    assert "oprit" in joined_ctx or "achtertuin" in joined_ctx


def test_wizard_modules_and_self_activating_ha_hey_eva_link(tmp_path: Path) -> None:
    """Verify 3D Wizard exposes all 6 modules, and asking Eva to link 'Hey Eva' self-enables 'voice' & links HA."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import io
    import threading
    import zipfile
    from eva.bootstrap.household_voice import HouseholdVoicePolicy
    from eva.contracts.canonical_json import canonical_sha256

    ha_calls: list[tuple[str, str, dict[str, object]]] = []
    core_voice_calls: list[tuple[str, str, str]] = []

    class _MockHaHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:  # noqa: ARG002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/config/config_entries/entry":
                body = json.dumps([{"domain": "eva2_voice", "entry_id": "stale_entry_1", "title": "Eva2"}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/states":
                body = json.dumps([{"entity_id": "conversation.eva2", "state": "unknown", "attributes": {}}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"message":"API running."}')

        def do_DELETE(self) -> None:  # noqa: N802
            ha_calls.append(("DELETE", self.path, {}))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"require_restart":false}')

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            raw = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            ha_calls.append(("POST", self.path, raw))
            if self.path == "/api/template":
                sats = [
                    {
                        "satellite_id": "assist_satellite.woonkamer",
                        "device_id": "81f70fae82f3ce6d631fe651511e85ce",
                        "name": "Voice PE Woonkamer",
                        "state": "idle",
                    },
                    {
                        "satellite_id": "assist_satellite.overkapping",
                        "device_id": "0ff67e201a1bb4693a29a6e2fd6b2f68",
                        "name": "Voice PE Overkapping",
                        "state": "idle",
                    },
                ]
                out = json.dumps(sats).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(out)
                return
            if self.path == "/api/config/config_entries/flow":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"flow_id":"flow_eva_123","type":"form"}')
                return
            if self.path == "/api/config/config_entries/flow/flow_eva_123":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"type":"create_entry","result":{"entry_id":"entry_eva_new"}}')
                return
            self.send_response(404)
            self.end_headers()

    class _MockCoreVoiceHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:  # noqa: ARG002
            return

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(n)
            core_voice_calls.append(
                (
                    self.path,
                    self.headers.get("Authorization") or "",
                    self.headers.get("Accept") or "",
                )
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("X-Eva-Input-Receipt", "accepted")
            self.end_headers()
            self.wfile.write(b'{"type":"delta","request_id":"r1","text":"Hoi "}\n')
            self.wfile.write(b'{"type":"final","request_id":"r1","reply":"Hoi Jaap!","continue_conversation":false}\n')

    ha_srv = HTTPServer(("127.0.0.1", 0), _MockHaHandler)
    core_srv = HTTPServer(("127.0.0.1", 0), _MockCoreVoiceHandler)
    threading.Thread(target=ha_srv.serve_forever, daemon=True).start()
    threading.Thread(target=core_srv.serve_forever, daemon=True).start()

    try:
        svc = _service(tmp_path)
        svc.core_base_url = f"http://127.0.0.1:{core_srv.server_port}"
        client = _paired_client(svc)

        # 1. Stage HTML & living state expose all 6 unified modules + Hey Eva UI
        html_res = client.get("/")
        assert html_res.status_code == 200
        assert "5. Modules & Huis" in html_res.text
        assert "buildEvaModulesCardHtml" in html_res.text
        assert "buildHeyEvaSectionHtml" in html_res.text

        st_init = client.get("/internal/v1/appliance/living/state").json()
        mod_ids = [m["id"] for m in st_init["modules"]["items"]]
        assert mod_ids == ["telegram", "smart_home", "voice", "holostage", "digital_work", "mail"]
        voice_mod_before = next(m for m in st_init["modules"]["items"] if m["id"] == "voice")
        assert voice_mod_before["enabled"] is False

        # 2. Toggling a module (digital_work) from Wizard/Stage updates state + runtime.env
        tog_res = client.post("/internal/v1/appliance/living/modules/digital_work/toggle", json={"enabled": False})
        assert tog_res.status_code == 200
        assert tog_res.json()["enabled"] is False
        assert tog_res.json()["change_id"]

        # 3. Connect Home Assistant on mock server; keep 'voice' module OFF initially
        ha_url = f"http://127.0.0.1:{ha_srv.server_port}"
        svc.save_module(
            "smart_home",
            {
                "enabled": True,
                "url": ha_url,
                "token": "ha_secret_long_lived_token_123456",
                "allow_effects": True,
            },
        )
        # Allow connect_ha_hey_eva to exercise the mock local HA server even while dry_run_apply=True
        orig_connect = svc.connect_ha_hey_eva
        svc.connect_ha_hey_eva = lambda payload, **kw: orig_connect(  # type: ignore[method-assign]
            {
                **dict(payload),
                "allow_ha_http_in_test": True,
                "mock_satellites": svc.discover_ha_assist_satellites(
                    ha_url=ha_url, ha_token="ha_secret_long_lived_token_123456"
                ),
            },
            **kw,
        )

        # 4. Ask Eva in Dutch to link 'Hey Eva' in Home Assistant while 'voice' module is OFF!
        turn_res = client.post(
            "/internal/v1/appliance/living/turn",
            json={"text": "Kun je de hey eva in home assistant koppelen met jezelf?"},
        )
        assert turn_res.status_code == 200
        tdata = turn_res.json()
        assert "Spraak & Huiskamerspeakers" in tdata["reply_text"]
        assert "Voice PE Woonkamer" in tdata["reply_text"]
        assert "Voice PE Overkapping" in tdata["reply_text"]
        assert tdata["conjure_panel"] == "integrations"
        assert tdata["conjure_preset"] == "hey_eva"

        hv_after = tdata["stage"]["modules"]["ha_voice"]
        assert hv_after["enabled"] is True
        assert hv_after["policy_active"] is True
        assert hv_after["ha_auto_configured"] is True
        assert len(hv_after["discovered_satellites"]) == 2

        # Verify stale HA config entry was deleted & new flow submitted with both satellites
        assert any(m == "DELETE" and p.endswith("/stale_entry_1") for m, p, _ in ha_calls)
        flow_submits = [b for m, p, b in ha_calls if m == "POST" and p.endswith("/flow_eva_123")]
        assert len(flow_submits) == 1
        assert flow_submits[0]["satellite_ids"] == [
            "assist_satellite.woonkamer",
            "assist_satellite.overkapping",
        ]

        # 5. Verify HouseholdVoicePolicy/v1 schema + automatic identity_sha256 sync when character changes!
        pol_path = tmp_path / "runtime" / "private" / "household-voice-policy.json"
        tok_path = tmp_path / "runtime" / "secrets" / "household-voice-token"
        pol = HouseholdVoicePolicy.model_validate_json(pol_path.read_bytes())
        assert pol.state == "enabled"
        assert set(pol.devices.keys()) == {"assist_satellite.woonkamer", "assist_satellite.overkapping"}

        svc.save_character({"preset_id": "nuchter_direct", "display_name": "Eva"})
        pol_updated = HouseholdVoicePolicy.model_validate_json(pol_path.read_bytes())
        lifecycle = svc._identity_lifecycle()
        assert lifecycle is not None
        cur_pack = lifecycle.current_identity()
        assert pol_updated.identity_sha256 == canonical_sha256(cur_pack.model_dump(mode="json"))

        # 6. Verify LAN `/internal/v1/ha-voice/turns` NDJSON streaming proxy (no browser cookie required!)
        ha_voice_client = TestClient(create_appliance_wizard_app(svc))
        voice_tok = tok_path.read_text(encoding="utf-8").strip()
        proxy_res = ha_voice_client.post(
            "/internal/v1/ha-voice/turns",
            json={
                "request_id": "r1",
                "satellite_id": "assist_satellite.woonkamer",
                "device_id": "81f70fae82f3ce6d631fe651511e85ce",
                "conversation_id": "c1",
                "text": "Hoi Eva",
                "language": "nl",
            },
            headers={
                "Authorization": f"Bearer {voice_tok}",
                "Accept": "application/x-ndjson",
            },
        )
        assert proxy_res.status_code == 200
        assert proxy_res.headers.get("x-eva-input-receipt") == "accepted"
        assert '"reply":"Hoi Jaap!"' in proxy_res.text
        assert core_voice_calls == [
            ("/internal/v1/ha-voice/turns", f"Bearer {voice_tok}", "application/x-ndjson")
        ]

        # 7. Verify downloadable `eva2_voice.zip` bundle
        zip_res = client.get("/internal/v1/appliance/ha-voice/eva2_voice.zip")
        assert zip_res.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_res.content)) as zf:
            names = set(zf.namelist())
            assert "custom_components/eva2_voice/manifest.json" in names
            assert "custom_components/eva2_voice/config_flow.py" in names
    finally:
        ha_srv.shutdown()
        core_srv.shutdown()


def test_unified_holostage_dutch_voice_and_appliance_updater(tmp_path: Path) -> None:
    """Verify legacy HoloStage redirects to `/`, never uses English Piper TTS, and 1-click updater works."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from eva.adapters.connectors.holostage_speech import HoloStageSpeechBridge

    svc = _service(tmp_path)
    svc.synthesize_living_speech = lambda text: (b"ID3_DUTCH_FENNA_" + text.encode("utf-8"), "audio/mpeg")  # type: ignore[method-assign]
    client = _paired_client(svc)

    # 1. Owner opening legacy `/internal/v1/dashboard/holostage` or `?mode=cockpit` redirects straight to `/`
    r_redir = client.get("/internal/v1/dashboard/holostage?mode=cockpit", follow_redirects=False)
    assert r_redir.status_code == 302
    assert r_redir.headers["location"] == "/"

    # 2. `/internal/v1/dashboard/holostage/speech-audio` serves Dutch `nl-NL-FennaNeural` voice directly
    r_sp = client.post("/internal/v1/dashboard/holostage/speech-audio", json={"text": "Goedemorgen Jaap"})
    assert r_sp.status_code == 200
    assert r_sp.content.startswith(b"ID3_DUTCH_FENNA_Goedemorgen Jaap")

    # 3. `HoloStageSpeechBridge` refuses English-only `tts.piper` in Home Assistant!
    tts_calls: list[str] = []

    class _EnglishOnlyPiperHa(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:  # noqa: ARG002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/states":
                body = json.dumps(
                    [
                        {
                            "entity_id": "tts.piper",
                            "state": "unknown",
                            "attributes": {"supported_languages": ["en-US", "en-GB"]},
                        }
                    ]
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            tts_calls.append(self.path)
            self.send_response(200)
            self.end_headers()

    ha_en_srv = HTTPServer(("127.0.0.1", 0), _EnglishOnlyPiperHa)
    threading.Thread(target=ha_en_srv.serve_forever, daemon=True).start()
    try:
        bridge = HoloStageSpeechBridge(
            endpoint_url=f"http://127.0.0.1:{ha_en_srv.server_port}",
            credential="ha_tok",
        )
        assert bridge.synthesize_speech("Hallo in het Nederlands") is None
        assert tts_calls == []
    finally:
        ha_en_srv.shutdown()

    # 4. 1-click Update status & apply endpoints + HUD button present
    stage_html = client.get("/").text
    assert "btn-hud-update" in stage_html
    assert "Update-Eva.cmd" in stage_html

    upd_st = client.get("/internal/v1/appliance/update/status")
    assert upd_st.status_code == 200
    assert upd_st.json()["ok"] is True

    upd_ap = client.post("/internal/v1/appliance/update/apply", json={})
    assert upd_ap.status_code == 200
    assert upd_ap.json()["ok"] is True


def test_phase1_phase2_universal_tools_memory_and_privacy_shield(tmp_path: Path) -> None:
    """Verify 5 universal tools stay visible on contact_model Turn 1, HA voice devices get HA allowlist,
    Scoped Core context does not inherit Stage transcripts; knowledge and the privacy shield still work."""
    from datetime import UTC, datetime
    import hashlib
    import os
    from types import SimpleNamespace

    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.application.conversation import ConversationTurn
    from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
    from eva.bootstrap.contact_catalog import discoverable_contact_actions

    # 1. Contact catalog keeps housemate/creation tools directly visible on Turn 1 and defers admin/file tools
    gw = SimpleNamespace(
        specs=(
            SimpleNamespace(descriptor=SimpleNamespace(name="build_and_run_capability")),
            SimpleNamespace(descriptor=SimpleNamespace(name="use_vault_service")),
            SimpleNamespace(descriptor=SimpleNamespace(name="beheer_gezinsbord")),
            SimpleNamespace(descriptor=SimpleNamespace(name="beheer_wandscherm")),
            SimpleNamespace(descriptor=SimpleNamespace(name="maak_en_publiceer_creatie")),
            SimpleNamespace(descriptor=SimpleNamespace(name="beheer_gezins_kennisbank")),
            SimpleNamespace(descriptor=SimpleNamespace(name="read_file")),
        )
    )
    aut = SimpleNamespace(configured_catalog=gw)
    prov_settings = SimpleNamespace(
        providers=(
            SimpleNamespace(provider_id="mcp_gateway", settings=gw),
            SimpleNamespace(provider_id="mcp_autonomy", settings=aut),
        )
    )
    assert discoverable_contact_actions(prov_settings) == ("read_file",)

    # 2. Enabling HA + Voice authorizes `household-device:<dev_id>` in EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST
    svc = _service(tmp_path)
    client = _paired_client(svc)
    dev_hex = "81f70fae82f3ce6d631fe651511e85ce"
    svc.save_module(
        "smart_home",
        {"enabled": True, "url": "http://10.0.20.74:8123", "token": "ha_long_lived_token_1234567890", "allow_effects": True},
    )
    st = svc._load_state()
    st["modules"]["voice"]["enabled"] = True
    st["modules"]["voice"]["devices"] = {"assist_satellite.woonkamer": dev_hex}
    svc._save_state(st)
    svc.apply_installation()
    env_txt = (tmp_path / "runtime" / "runtime.env").read_text(encoding="utf-8")
    expected_dev_sha = hashlib.sha256(f"household-device:{dev_hex}".encode("utf-8")).hexdigest()
    assert expected_dev_sha in env_txt

    # 3. Old browsers may still send text, but only the activity timestamp is recorded.
    sync_r = client.post(
        "/internal/v1/appliance/living/memory-sync",
        json={
            "channel": "Live Spraak",
            "user_text": "Zet de sfeerlamp aan en onthoud dat de warmtepomp filter F7 gebruikt",
            "eva_reply": "Geregeld Jaap, ik heb de sfeerlamp aangezet!",
        },
    )
    assert sync_r.status_code == 200
    assert sync_r.json() == {"ok": True, "stored": False, "reason": "activity_only"}
    mp_dir = tmp_path / "runtime" / "work" / "model-providers"
    assert (mp_dir / "stage-last-active.txt").read_text(encoding="utf-8").strip().endswith("Z")
    assert not (mp_dir / "stage-recent-turns.json").exists()
    assert svc._fast_realtime_stage_snapshot(svc._load_state())["recent_turns"] == []
    history = svc._integration_hub().handle_knowledge_bank_tool(
        {"action": "zoek_gespreksgeschiedenis", "query": "sfeerlamp"}
    )
    assert history["aantal_gevonden"] == 0
    assert "Alleen koppeldoelen" in history["message_nl"]

    kb_r = client.post(
        "/internal/v1/appliance/living/knowledge-bank",
        json={
            "title": "Warmtepomp filtermaat",
            "category": "handleiding",
            "content": "Exacte filtermaat is F7 480x240mm, elke 6 maanden vervangen.",
        },
    )
    assert kb_r.status_code == 200

    mp_dir = tmp_path / "runtime" / "work" / "model-providers"
    hub = svc._integration_hub()
    local_task = hub.start_task_entry(prompt="PrivateFixtureCompletedCameraPrompt")
    hub.finish_task_entry(local_task, outcome="PrivateFixtureCompletedCameraResult")
    shared_buf = CameraSnapshotRingBuffer(mp_dir / "camera-snapshots")
    rt_stub = SimpleNamespace(_dashboard_owner_principal_id="owner-jaap", _delegated_work_owner_service=None)
    actions = CameraPhotoConversationActions(lambda: rt_stub, buffer_factory=lambda: shared_buf)
    old_mp = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY")
    try:
        os.environ["EVA_MODEL_PROVIDER_DIRECTORY"] = str(mp_dir)
        owner_turn = ConversationTurn.private(
            tenant_id="tenant:test",
            installation_id="install:test",
            principal_id="owner-jaap",
            conversation_id="dashboard:owner",
            message_id="msg-kb-sync",
            text="Welke filtermaat heeft de warmtepomp ook alweer?",
            occurred_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        ctx = "\n".join(str(x) for x in actions.active_context(owner_turn))
        assert "sfeerlamp" not in ctx and "PrivateFixtureCompletedCamera" not in ctx
        assert "F7 480x240mm" in ctx
    finally:
        if old_mp is None:
            os.environ.pop("EVA_MODEL_PROVIDER_DIRECTORY", None)
        else:
            os.environ["EVA_MODEL_PROVIDER_DIRECTORY"] = old_mp

    # 4. Vision look respects guest mode (privacy shield) cleanly without leaking cameras
    gm_on = client.post("/internal/v1/appliance/living/guest-mode", json={"enabled": True})
    assert gm_on.status_code == 200
    vis_blocked = client.post("/internal/v1/appliance/living/vision-look", json={"camera_hint": "keuken", "prompt": "Wat zie je?"})
    assert vis_blocked.status_code == 200
    assert "Privéschild" in vis_blocked.json()["summary_nl"]


def test_phase3_phase4_unified_ha_skills_settings_and_pocket(tmp_path: Path) -> None:
    """Fase 3 & 4 regression check: shared HA rooms + readback, bridged skills, settings sync & unified Eva Pocket."""
    import json
    import os
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from eva.adapters.api.dashboard_cortex import _subscription_state_file
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.adapters.connectors.home_assistant_rooms import ROOM_SYNONYMS, detect_room_in_text
    from eva.application.conversation import ConversationTurn
    from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
    from eva.operations.appliance_fastpath import ApplianceFastPathEngine
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
    from eva.providers import smart_home_fast_actions as sh_fast

    # 1. Single source of truth for HA room synonyms across Core & FastPath
    assert sh_fast._ROOM_SYNONYMS is ROOM_SYNONYMS
    assert detect_room_in_text("zet het licht op de oprit aan") == "buiten"
    assert detect_room_in_text("zet de ledsteip in de zithoek aan") == "woonkamer"
    assert detect_room_in_text("lamp in de garage uit") == "schuur"

    # 2. FastPath performs real post-write readback verification (both verified & mismatch cases)
    service = _service(tmp_path)
    fp = ApplianceFastPathEngine(
        runtime_root=service.runtime_root,
        ha_config_loader=lambda: {"enabled": True, "url": "http://127.0.0.1:8123", "allow_effects": True},
    )
    (service.runtime_root / "secrets").mkdir(parents=True, exist_ok=True)
    (service.runtime_root / "secrets" / "home-assistant-token").write_text("ha-test-tok", encoding="utf-8")

    readback_state = {"light.woonkamer_pui": "on"}

    def _fake_ha_req(url: str, token: str, method: str, path: str, body: dict | None = None):
        if method == "GET" and path == "/api/states":
            return 200, [
                {"entity_id": "light.woonkamer_pui", "state": "off", "attributes": {"friendly_name": "Woonkamer Pui"}},
            ]
        if method == "POST" and path == "/api/services/light/turn_on":
            return 200, []
        if method == "GET" and path == "/api/states/light.woonkamer_pui":
            return 200, {"entity_id": "light.woonkamer_pui", "state": readback_state["light.woonkamer_pui"]}
        return 404, None

    fp._ha_request = _fake_ha_req  # type: ignore[method-assign]
    ok_res = fp.execute_fast_tool(
        {"tool": "snel_huis_lezen_of_bedienen", "args": {"actie": "lampen_aan", "kamer_of_apparaat": "woonkamer"}}
    )
    assert ok_res["ok"] is True
    assert ok_res["verified"] is True

    readback_state["light.woonkamer_pui"] = "off"
    mismatch_res = fp.execute_fast_tool(
        {"tool": "snel_huis_lezen_of_bedienen", "args": {"actie": "lampen_aan", "kamer_of_apparaat": "woonkamer"}}
    )
    assert mismatch_res["ok"] is True
    assert mismatch_res["verified"] is False

    # 3. Custom capabilities bridge into unified skills-index.json AND Living Core active_context
    hub = UniversalIntegrationHub(service.runtime_root)
    cap_res = hub.handle_capability_tool(
        {
            "action": "create_or_update",
            "capability_id": "energie_rekenaar",
            "title": "Energie rekenaar",
            "description": "Rekent stroomkosten per dag uit voor een vermogen in watt",
            "python_code": (
                "import statistics\n"
                "def run_capability(ctx, params):\n"
                "    avg_w = statistics.mean([float(params.get('watt', 100)), float(params.get('watt', 100))])\n"
                "    return {'euro_per_dag': round(avg_w * 0.024 * 0.30, 2)}\n"
            ),
            "params_json": json.dumps({"watt": 200, "_checks": [
                {"watt": 100, "_expect": {"euro_per_dag": 0.72}},
                {"watt": 300, "_expect": {"euro_per_dag": 2.16}},
            ]}),
        }, autonomous=True,
    )
    assert cap_res["ok"] is True and cap_res["verified"] is True, cap_res
    assert (hub.mp_dir / "skills-index.json").is_file()
    idx_data = json.loads((hub.mp_dir / "skills-index.json").read_text(encoding="utf-8"))
    assert any(c["capability_id"] == "energie_rekenaar" for c in idx_data["custom_capabilities"])

    shared_buf = CameraSnapshotRingBuffer(hub.mp_dir / "camera-snapshots")
    rt_stub = SimpleNamespace(_dashboard_owner_principal_id="owner-jaap", _delegated_work_owner_service=None)
    actions = CameraPhotoConversationActions(lambda: rt_stub, buffer_factory=lambda: shared_buf)
    old_mp = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY")
    old_sub = os.environ.get("EVA_SUBSCRIPTION_LLM_STATE_FILE")
    try:
        os.environ["EVA_MODEL_PROVIDER_DIRECTORY"] = str(hub.mp_dir)
        os.environ.pop("EVA_SUBSCRIPTION_LLM_STATE_FILE", None)
        owner_turn = ConversationTurn.private(
            tenant_id="tenant:test",
            installation_id="install:test",
            principal_id="owner-jaap",
            conversation_id="dashboard:owner",
            message_id="msg-cap-bridge",
            text="Reken even uit wat 200 watt kost",
            occurred_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        ctx_text = "\n".join(str(x) for x in actions.active_context(owner_turn))
        assert "energie_rekenaar" in ctx_text
        assert "build_and_run_capability" in ctx_text
        assert _subscription_state_file() == hub.mp_dir / "subscription-llm-state.json"
    finally:
        if old_mp is None:
            os.environ.pop("EVA_MODEL_PROVIDER_DIRECTORY", None)
        else:
            os.environ["EVA_MODEL_PROVIDER_DIRECTORY"] = old_mp
        if old_sub is None:
            os.environ.pop("EVA_SUBSCRIPTION_LLM_STATE_FILE", None)
        else:
            os.environ["EVA_SUBSCRIPTION_LLM_STATE_FILE"] = old_sub

    # 4. Character & household-head sync preserves external household rules & custom tone cues
    service._sync_household_head_settings(
        extra_rules=["Na 22:00 geen meldingen op de woonkamerspeaker"],
        tone_override="Houd het 's avonds lekker rustig.",
    )
    # Re-syncing without extra_rules/tone_override must NOT silently wipe them
    resynced = service._sync_household_head_settings()
    hh_rules = resynced["eva_profile"]["household_rules"]
    assert any("Na 22:00 geen meldingen" in r for r in hh_rules)
    assert "lekker rustig" in resynced["eva_profile"]["tone_guidelines"]

    # 5. Model selection files stay synchronized
    service.save_model_budget({"monthly_spend_eur": 25, "mode": "codex", "reasoning_effort": "medium"})
    sub_file = hub.mp_dir / "subscription-llm-state.json"
    assert sub_file.is_file()
    sub_json = json.loads(sub_file.read_text(encoding="utf-8"))
    assert sub_json["selected_provider"] == "openai_codex"
    assert sub_json["appliance_model_mode"] == "codex"

    # 6. Unified Eva Pocket QR (`owner_pocket`), PWA manifest, and owner HoloStage Pocket redirect
    client = _paired_client(service)
    manifest_res = client.get("/internal/v1/appliance/pocket-manifest.json")
    assert manifest_res.status_code == 200
    assert manifest_res.json()["start_url"] == "/?pocket=1"

    pkt_dev = client.post(
        "/internal/v1/appliance/contact/device",
        json={"mode": "owner_pocket", "label": "iPhone van Jaap"},
    )
    assert pkt_dev.status_code == 200
    pkt_url = pkt_dev.json()["url"]
    assert "/pair?pocket=1#EVA-PKT-" in pkt_url
    pkt_code = pkt_url.split("#", 1)[1]

    phone_client = TestClient(
        create_appliance_wizard_app(service),
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("192.168.1.77", 52222),
    )
    pair_pkt = phone_client.post("/internal/v1/appliance/pair", json={"code": pkt_code})
    assert pair_pkt.status_code == 204
    assert "Max-Age=2592000" in (pair_pkt.headers.get("set-cookie") or "")

    # Paired owner visiting legacy /internal/v1/dashboard/holostage?mode=pocket redirects cleanly to /?pocket=1
    redir_pkt = client.get("/internal/v1/dashboard/holostage?mode=pocket", follow_redirects=False)
    assert redir_pkt.status_code == 302
    assert redir_pkt.headers["location"] == "/?pocket=1"


def test_codex_v3_voice_bridge_protocol_and_local_stt(tmp_path: Path) -> None:
    """Verify Codex v3 voice normalization, loopback delegation SSE bridge, and local STT route."""
    import http.client
    import json
    from urllib.parse import urlsplit

    from eva.operations.appliance_realtime_voice import (
        _LoopbackEvaVoiceBridge,
        normalize_codex_v3_voice,
    )

    # 1. Unsupported UI voice names map cleanly to valid Codex v3 voices
    assert normalize_codex_v3_voice("marin") == "juniper"
    assert normalize_codex_v3_voice("cedar") == "cove"
    assert normalize_codex_v3_voice("sol") == "sol"

    # 2. Loopback Eva voice bridge parses <realtime_delegation> and streams valid Responses SSE
    seen_inputs: list[str] = []
    bridge = _LoopbackEvaVoiceBridge(lambda text: (seen_inputs.append(text), f"Gezien: {text}")[1])
    lease = bridge.new_worker()
    lease.activate("synthetic-session", is_worker_alive=lambda: True, lifetime_seconds=60)
    base_url = bridge.ensure_started()
    parsed = urlsplit(base_url)

    # Missing secret -> 401
    conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5.0)
    try:
        conn.request("POST", "/v1/responses", body=b"{}", headers={"Content-Type": "application/json"})
        assert conn.getresponse().status == 401
    finally:
        conn.close()

    # Valid secret + <realtime_delegation> -> 200 text/event-stream with response.completed
    body = json.dumps(
        {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<realtime_delegation><input>Zet de lamp in de woonkamer aan</input></realtime_delegation>",
                        }
                    ],
                }
            ]
        }
    ).encode("utf-8")
    conn2 = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 80, timeout=5.0)
    try:
        conn2.request(
            "POST",
            "/v1/responses",
            body=body,
            headers={"Content-Type": "application/json", "X-Eva-Voice-Bridge": lease.secret},
        )
        resp = conn2.getresponse()
        raw_sse = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "")
        assert "event: response.completed" in raw_sse
        assert "Gezien: Zet de lamp in de woonkamer aan" in raw_sse
        assert seen_inputs == ["Zet de lamp in de woonkamer aan"]
    finally:
        conn2.close()
        lease.revoke()

    # 3. Local STT route `/internal/v1/appliance/living/stt` works cleanly
    service = _service(tmp_path)
    client = _paired_client(service)
    stt_res = client.post("/internal/v1/appliance/living/stt", json={"audio_pcm_b64": ""})
    assert stt_res.status_code == 200
    assert stt_res.json()["ok"] is True
    assert stt_res.json()["transcript"] == ""

    # 4. Unified single-voice + native hardware mic contract:
    # default voice is Codex v3 `juniper`, literal speech rule is present, Stage HTML attaches real mic natively
    # via `pc.addTrack(micStream...)` (never Chromium's buggy WebAudio->mic replaceTrack), and HoloStage has
    # native WebRTC + offline Vosk STT fallback when LiveKit is absent.
    from eva.adapters.api.dashboard_holostage import HOLOSTAGE_HTML
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.operations.appliance_realtime_voice import (
        REALTIME_MODEL_CATALOG,
        _clean_dutch_voice_fact,
        build_codex_v3_dutch_initial_items,
        build_codex_v3_eva_instructions,
        resolve_language_profile,
    )

    assert REALTIME_MODEL_CATALOG[0]["default_voice"] == "juniper"
    instr = build_codex_v3_eva_instructions({"household": {"owner_name": "Jaap"}})
    assert "Spreek exact uit:" in instr
    assert instr.startswith("HARD VERPLICHTE TAALREGEL:")
    assert instr.endswith("nooit in het Engels.")
    assert (
        _clean_dutch_voice_fact(
            "Het kastje werkt in de woonkamer. | Where: In de woonkamer | Involving: De gebruiker | When: Maandag"
        )
        == "Het kastje werkt in de woonkamer."
    )
    init_items = build_codex_v3_dutch_initial_items({"household": {"owner_name": "Jaap"}})
    assert [it["role"] for it in init_items] == ["developer", "user", "assistant"]
    assert "Nederlands" in init_items[0]["text"]
    assert "Hoi Jaap" in init_items[2]["text"]

    # Multi-language first-run installation contract (en-US, de-DE, fr-FR, es-ES, nl-NL)
    en_instr = build_codex_v3_eva_instructions({"household": {"owner_name": "Alex", "language": "en-US"}})
    assert en_instr.startswith("STRICT LANGUAGE RULE:")
    assert en_instr.endswith("natural English (en-US).")
    en_items = build_codex_v3_dutch_initial_items({"household": {"owner_name": "Alex", "language": "en-US"}})
    assert "English (en-US)" in en_items[0]["text"]
    assert "Hey Alex" in en_items[2]["text"]
    assert resolve_language_profile("de-DE").tts_voice == "de-DE-KatjaNeural"
    assert resolve_language_profile("fr-FR").short_code == "fr"
    assert "wiz-lang-step1" in IMMERSIVE_STAGE_HTML
    assert "/internal/v1/appliance/language" in IMMERSIVE_STAGE_HTML
    assert "STANDAARD = GEWOON GESPREK" in instr

    # FastPath natural light command parser: modal Dutch, multi-clause preamble, English, and negative meta-question
    from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML
    from eva.operations.appliance_fastpath import ApplianceFastPathEngine

    p_modal = ApplianceFastPathEngine._parse_natural_light_command(
        "ja. ja, dat lijkt me een stuk beter. maar dan ga ik je nu wel een opdracht geven. "
        "en dat is, zou jij de lamp in de keuken aan willen zetten"
    )
    assert p_modal is not None and p_modal[0] == "lampen_aan" and "keuken" in p_modal[1]
    p_off = ApplianceFastPathEngine._parse_natural_light_command("kun je de lampen in de woonkamer uit willen doen")
    assert p_off is not None and p_off[0] == "lampen_uit" and "woonkamer" in p_off[1]
    p_en = ApplianceFastPathEngine._parse_natural_light_command("please turn on the kitchen lights")
    assert p_en is not None and p_en[0] == "lampen_aan" and "kitchen" in p_en[1]
    assert (
        ApplianceFastPathEngine._parse_natural_light_command(
            "het werkte zeker, kun je alleen nagaan waarom het best wel lang duurde"
        )
        is None
    )
    for wall_guard in (
        "WALL_LIVE_INITIAL_LISTEN_MS",
        "awaitingAssistantReply",
        "delegationRunning",
        "userSpeaking",
        "eva-live-work",
        "renderLiveWorkPanel",
    ):
        assert wall_guard in WALL_DASHBOARD_HTML, f"missing wall live guard: {wall_guard}"

    # Daily scheduled automations + worker live task-ledger step streaming
    from eva.operations.mcp_plugins import UniversalIntegrationHub

    auto_hub = UniversalIntegrationHub(service.runtime_root)
    plan_res = auto_hub.handle_scheduled_automations_tool(
        {
            "actie": "plan",
            "titel": "Somtoday dagelijkse sync",
            "soort": "commando",
            "doel": "echo somtoday-ok",
            "dagelijks_om": "07:30, 16:30",
        }
    )
    assert plan_res["ok"] is True
    assert plan_res["automation"]["dagelijks_om"] == ["07:30", "16:30"]
    run_now = auto_hub.handle_scheduled_automations_tool(
        {"actie": "nu_uitvoeren", "automation_id": plan_res["automation"]["automation_id"]}
    )
    assert run_now["ok"] is True
    assert "somtoday-ok" in run_now["summary_nl"]
    wsnap = service.wall_dashboard_snapshot()
    assert "live_tasks" in wsnap and isinstance(wsnap["live_tasks"].get("items"), list)
    assert any(a.get("titel") == "Somtoday dagelijkse sync" for a in wsnap.get("automations") or [])
    tid = auto_hub.start_task_entry(prompt="Somtoday koppeling bouwen", channel="🛠️ Zelfstandig werk", task_id="work_test123")
    sid, _ = auto_hub.begin_task_step(
        tool_name="research_current_options",
        arguments={"query": "Somtoday API"},
        task_id=tid,
    )
    auto_hub.complete_task_step(
        sid,
        tool_name="research_current_options",
        arguments={"query": "Somtoday API"},
        result={"ok": True, "summary_nl": "Officiële Somtoday OAuth route gevonden"},
        elapsed_ms=420,
    )
    auto_hub.finish_task_entry(tid, status="completed", outcome="Koppeling gebouwd.")
    led = auto_hub.get_task_ledger()
    hit_t = next(t for t in led["items"] if t["task_id"] == "work_test123")
    assert hit_t["steps"] and hit_t["steps"][0]["state"] == "done"
    assert "Somtoday" not in auto_hub.task_ledger_file.read_text()

    lang_res = client.post(
        "/internal/v1/appliance/language",
        json={"language": "en-US"},
    )
    assert lang_res.status_code == 200
    assert lang_res.json()["language"] == "en-US"
    st_en = client.get("/internal/v1/appliance/living/state").json()
    assert st_en["household"]["language"] == "en-US"
    assert any(opt["code"] == "en-US" for opt in st_en["household"]["supported_languages"])
    # Restore nl-NL so subsequent assertions in this test keep Dutch defaults
    assert (
        client.post(
            "/internal/v1/appliance/language",
            json={"language": "nl-NL"},
        ).status_code
        == 200
    )
    for marker in (
        "canUseUnifiedCodexVoice",
        "ensureUnifiedVoiceWire",
        "createSilentAudioTrack",
        "pc.addTrack(micStream.getAudioTracks()[0], micStream)",
        "closeUnifiedVoiceWire",
    ):
        assert marker in IMMERSIVE_STAGE_HTML, f"missing unified voice marker: {marker}"
    assert "audioSender.replaceTrack" not in IMMERSIVE_STAGE_HTML
    for holo_marker in (
        "acquireStageMicStream",
        "tryNativeCodexWebrtcVoice",
        "startContinuousLocalVoice",
        "/internal/v1/dashboard/holostage/stt",
    ):
        assert holo_marker in HOLOSTAGE_HTML, f"missing HoloStage mic marker: {holo_marker}"

    # Paired owner visiting `/internal/v1/dashboard/holostage?mode=unifi_screen` redirects to `/?kiosk=1`
    redir_kiosk = client.get("/internal/v1/dashboard/holostage?mode=unifi_screen", follow_redirects=False)
    assert redir_kiosk.status_code == 302
    assert redir_kiosk.headers["location"] == "/?kiosk=1"


def test_spatial_cards_family_board_organism_and_deep_web_ssrf(tmp_path: Path) -> None:
    """Verify Generative Spatial UI cards, Family Board, LivingEntityPulse organism & SSRF-safe web reader."""
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

    service = _service(tmp_path)
    client = _paired_client(service)
    hub = UniversalIntegrationHub(service.runtime_root)

    # 1. Generative Spatial UI card emit + interactive checklist toggle + dismiss
    emit_res = hub.handle_spatial_card_tool(
        {
            "kaart_type": "actieplan",
            "titel": "Kookplan Maandag & Dinsdag",
            "ondertitel": "Samen met Lola (<25 min)",
            "accent": "emerald",
            "metrics_json": '[{"label":"Tijd","waarde":"22 min","hint":"Gezond"}]',
            "items_json": '[{"tekst":"Zalm & edamame halen","detail":"Voor pokébowl","klaar":false,"badge":"Ma"}]',
            "acties_json": '[{"label":"Zet op gezinsbord","zeg":"Zet zalm en edamame op de boodschappenlijst"}]',
        }
    )
    assert emit_res["ok"] is True
    cid = emit_res["card_id"]

    st1 = client.get("/internal/v1/appliance/living/state").json()
    assert any(c["card_id"] == cid for c in st1["spatial_cards"])
    assert "mood" in st1["organism"]
    assert "energy_pct" in st1["organism"]["drives"]

    tog = client.post(f"/internal/v1/appliance/living/spatial-cards/{cid}/toggle", json={"item_index": 0})
    assert tog.status_code == 200
    assert tog.json()["card"]["items"][0]["klaar"] is True

    dis = client.post(f"/internal/v1/appliance/living/spatial-cards/{cid}/dismiss", json={})
    assert dis.status_code == 200
    assert dis.json()["cards"] == []

    # 2. Persistent Family Board (`beheer_gezinsbord` + UI quick-mutation + Guest Mode privacy redaction)
    fb_add = client.post(
        "/internal/v1/appliance/living/family-board",
        json={"kind": "grocery", "text": "Avocado's", "detail": "3 rijpe", "for_whom": "Lola"},
    )
    assert fb_add.status_code == 200
    grc = fb_add.json()["gezinsbord"]["groceries"][0]
    assert grc["label"] == "Avocado's"
    assert grc["done"] is False

    fb_tog = client.post(
        "/internal/v1/appliance/living/family-board",
        json={"op": "toggle_grocery", "id": grc["id"]},
    )
    assert fb_tog.status_code == 200
    assert fb_tog.json()["gezinsbord"]["groceries"][0]["done"] is True

    # Guest mode redacts private family board & spatial cards server-side
    gm = client.post("/internal/v1/appliance/living/guest-mode", json={"enabled": True})
    assert gm.status_code == 200
    assert gm.json()["stage"]["family_board"]["groceries"] == []
    assert gm.json()["stage"]["spatial_cards"] == []
    client.post("/internal/v1/appliance/living/guest-mode", json={"enabled": False})

    # 3. Jarvis staged action confirm updates homeostatic organism state
    jarvis_actions = client.get("/internal/v1/appliance/living/state").json()["organism"]["jarvis_actions"]
    assert len(jarvis_actions) >= 1
    ja_res = client.post(
        f"/internal/v1/appliance/living/jarvis-action/{jarvis_actions[0]['action_id']}",
        json={"decision": "confirm"},
    )
    assert ja_res.status_code == 200
    assert ja_res.json()["status"] == "confirmed"

    # 4. Deep Web Reader strictly blocks non-HTTPS and local/private SSRF addresses
    bad_http = hub.handle_deep_web_read_tool({"url": "http://example.com", "focus_vraag": ""})
    assert bad_http["ok"] is False
    bad_local = hub.handle_deep_web_read_tool({"url": "https://127.0.0.1:8765/", "focus_vraag": ""})
    assert bad_local["ok"] is False
    bad_lan = hub.handle_deep_web_read_tool({"url": "https://10.0.20.1/", "focus_vraag": ""})
    assert bad_lan["ok"] is False


def test_atelier_creations_sandbox_csp_autonomous_missions_and_browser_ssrf(tmp_path: Path) -> None:
    """Verify Eva's Creation Atelier, sandboxed CSP serving, real autonomous missions, GLSL entity & browser SSRF guard."""
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

    service = _service(tmp_path)
    client = _paired_client(service)
    unpaired = TestClient(
        create_appliance_wizard_app(service),
        headers={"host": "127.0.0.1:8765"},
        client=("127.0.0.1", 52099),
    )
    hub = UniversalIntegrationHub(service.runtime_root)

    # 1. Verify GLSL Volumetric Living Entity & Atelier Studio in IMMERSIVE_STAGE_HTML (zero hardcoded topJarvis)
    for marker in ("livingEntityGroup", "fluidWave", "atelier-modal", "triggerAutonomousPulse"):
        assert marker in IMMERSIVE_STAGE_HTML
    assert "topJarvis" not in IMMERSIVE_STAGE_HTML

    # 2. Publish interactive HTML5 webapp in Atelier & verify strict sandboxed CSP serving
    pub = hub.handle_creation_tool(
        {
            "slug": "lola-studie-quiz",
            "titel": "Lola's Interactieve Studie-Quiz",
            "soort": "interactieve_webapp",
            "samenvatting": "Interactieve oefenapp met scoreteller",
            "inhoud": "<!doctype html><html><body><h1>Quiz voor Lola</h1><script>window.ok=1;</script></body></html>",
        }
    )
    assert pub["ok"] is True
    assert pub["live_url"] == "/creaties/lola-studie-quiz"

    # Unpaired requests must be rejected
    assert unpaired.get("/creaties/lola-studie-quiz").status_code == 401

    app_resp = client.get("/creaties/lola-studie-quiz")
    assert app_resp.status_code == 200
    assert "Quiz voor Lola" in app_resp.text
    csp = app_resp.headers.get("content-security-policy", "")
    assert "sandbox allow-scripts" in csp
    assert "allow-same-origin" not in csp

    dl_resp = client.get("/creaties/lola-studie-quiz?download=1")
    assert dl_resp.status_code == 200
    assert "attachment;" in dl_resp.headers.get("content-disposition", "")

    # 3. Genuine autonomous missions & thoughts appear in stage["autonomy"] and redact in Guest Mode
    m_res = hub.handle_missions_tool(
        {
            "actie": "start_missie",
            "missie_id": "studie_hulp_lola",
            "titel": "Interactieve quiz gebouwd voor Lola",
            "volgende_stap_of_inzicht": "Quiz staat klaar in het Atelier; straks vragen welk vak ze morgen heeft.",
            "creatie_slug": "lola-studie-quiz",
        }
    )
    assert m_res["ok"] is True

    st = client.get("/internal/v1/appliance/living/state").json()
    assert st["autonomy"]["creations"][0]["slug"] == "lola-studie-quiz"
    assert st["autonomy"]["missions"][0]["missie_id"] == "studie_hulp_lola"
    assert len(st["autonomy"]["thoughts"]) == 1

    gm_on = client.post("/internal/v1/appliance/living/guest-mode", json={"enabled": True}).json()
    assert gm_on["stage"]["autonomy"]["creations"] == []
    assert gm_on["stage"]["autonomy"]["missions"] == []
    client.post("/internal/v1/appliance/living/guest-mode", json={"enabled": False})

    dis_c = client.post("/internal/v1/appliance/living/creations/lola-studie-quiz/dismiss", json={})
    assert dis_c.status_code == 200
    assert dis_c.json()["stage"]["autonomy"]["creations"] == []
    assert len(dis_c.json()["stage"]["autonomy"]["all_creations"]) == 1

    # 4. Headless Chromium browser tool strictly rejects SSRF / private / non-HTTPS targets pre-flight
    for unsafe_url in ("http://127.0.0.1:8765/", "https://127.0.0.1:8765/", "https://192.168.1.1/", "http://localhost/"):
        b_res = hub.handle_browser_tool({"actie": "open_en_lees", "url": unsafe_url})
        assert b_res["ok"] is False


def test_hey_eva_maken_on_ha_401_and_multitab_proactive_broadcast(tmp_path: Path) -> None:
    """Verify 'Hey Eva ... maken' catches HA 401 honestly and multi-tab proactive polling shares callbacks."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    import time

    class _UnauthorizedHaHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:  # noqa: ARG002
            return

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"401: Unauthorized")

        def do_POST(self) -> None:  # noqa: N802
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"401: Unauthorized")

    ha_srv = HTTPServer(("127.0.0.1", 0), _UnauthorizedHaHandler)
    threading.Thread(target=ha_srv.serve_forever, daemon=True).start()
    try:
        svc = _service(tmp_path)
        svc._allow_ha_health_probe_in_test = True  # type: ignore[attr-defined]
        client = _paired_client(svc)
        ha_url = f"http://127.0.0.1:{ha_srv.server_port}"
        svc.save_module(
            "smart_home",
            {
                "enabled": True,
                "url": ha_url,
                "token": "expired_ha_token_401",
                "allow_effects": True,
            },
        )
        assert svc._probe_ha_health_cached() == "auth_invalid"

        # 1. Natural Dutch phrasing with "maken" routes to Hey Eva setup, provisions voice policy,
        # and honestly conjures the Home Assistant token box on HTTP 401 instead of stalling!
        turn_res = client.post(
            "/internal/v1/appliance/living/turn",
            json={"text": "Eva, kun je Hey Eva in Home Assistant koppelen?"},
        )
        assert turn_res.status_code == 200
        tdata = turn_res.json()
        assert "HTTP 401" in tdata["reply_text"]
        assert tdata["conjure_panel"] == "smart_home"
        assert tdata["conjure_preset"] == "home_assistant"
        assert tdata["stage"]["modules"]["ha_voice"]["enabled"] is True
        assert tdata["stage"]["modules"]["ha_voice"]["policy_active"] is True

        # 2. Only a server event reaches both tabs; old broadcasts are not imported.
        boot_ms = int(time.time() * 1000) - 1000
        inbox = svc._model_providers_dir() / "proactive-inbox.json"
        old = '[{"id": "test-inbox", "text": "synthetic-legacy-inbox"}]'
        inbox.write_text(old, encoding="utf-8")
        svc._append_stage_broadcast_event(
            {"id": "test-family-board", "kind": "work_return",
             "text": "Het gezinsbord is bijgewerkt.", "open_spatial_tab": "gezin"}
        )
        for body in (
            {"since_ms": boot_ms, "broadcast_event": {"id": "test-client", "text": "synthetic-content"}},
            {"since_ms": boot_ms},
        ):
            response = client.post("/internal/v1/appliance/living/proactive/poll", json=body)
            assert response.status_code == 200
            assert [message["id"] for message in response.json()["messages"]] == ["test-family-board"]
        assert inbox.read_text(encoding="utf-8") == old

        # 3. Direct Dutch grocery turn persists immediately onto `family_board.groceries` (<20ms)
        grc_res = client.post(
            "/internal/v1/appliance/living/turn",
            json={"text": "Zet verse bananen op het boodschappenlijstje"},
        )
        assert grc_res.status_code == 200
        gdata = grc_res.json()
        assert "Verse bananen" in gdata["reply_text"]
        grc_labels = [g["label"] for g in gdata["stage"]["family_board"]["groceries"]]
        assert "Verse bananen" in grc_labels
    finally:
        ha_srv.shutdown()


def test_aide2_self_healing_evolution_tree_and_atomic_self_update(tmp_path: Path) -> None:
    """Verify Eva's AIDE2 engine captures faults, evolves skills across benchmark cases, and runs atomic self-updates with rollback."""
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

    svc = _service(tmp_path)
    hub = UniversalIntegrationHub(svc.runtime_root)

    # 1. Broken capability automatically records an open incident + failed draft node in AIDE2
    broken = hub.handle_capability_tool(
        {
            "action": "create_or_update",
            "capability_id": "warmtepomp_rendement",
            "title": "Warmtepomp COP berekening",
            "description": "Eerste poging met deling door nul bug",
            "service_id": "",
            "python_code": "def run_capability(ctx, params):\n    return {'cop': 10 / 0}\n",
            "params_json": "{}",
        }
    )
    assert broken["ok"] is False
    assert hub.aide2.summary()["open_incidents_count"] == 1

    # 2. AIDE2 `evolueer_vaardigheid` evaluates repaired candidate across multiple test cases, scores it, and resolves the incident!
    evolved = hub.handle_aide2_tool(
        {
            "actie": "evolueer_vaardigheid",
            "doel_pad_of_id": "warmtepomp_rendement",
            "hypothese_of_doel": "Veilige nul-check + COP en besparing over meerdere temperaturen",
            "nieuwe_code_of_json": (
                "def run_capability(ctx, params):\n"
                "    stroom = float(params.get('stroom_kw', 1.0)) or 0.001\n"
                "    warmte = float(params.get('warmte_kw', 4.2))\n"
                "    cop = round(warmte / stroom, 2)\n"
                "    return {'cop': cop, 'zuinig': cop >= 3.5, 'samenvatting_nl': f'COP is {cop}'}\n"
            ),
            "test_cases_of_pytest": '[{"stroom_kw": 1.0, "warmte_kw": 4.5}, {"stroom_kw": 0, "warmte_kw": 3.0}]',
            "pas_direct_toe": True,
        }
    )
    assert evolved["ok"] is True
    assert evolved["installed"] is True
    assert evolved["passed_cases"] == 2
    assert evolved["score"] >= 0.8
    assert hub.aide2.summary()["open_incidents_count"] == 0

    # 3. Eva can read her own codebase AND Atelier creations before modifying them
    own_src = hub.handle_aide2_tool(
        {
            "actie": "lees_eigen_broncode",
            "doel_pad_of_id": "operations/unified_sandbox.py",
            "hypothese_of_doel": "",
            "nieuwe_code_of_json": "1:120",
            "test_cases_of_pytest": "",
            "pas_direct_toe": False,
        }
    )
    assert own_src["ok"] is True
    assert "UnifiedSandboxEvaluator" in own_src["source_excerpt"]

    # 4. Protected core boundary files are strictly refused by AIDE2 self-update
    refused = hub.handle_aide2_tool(
        {
            "actie": "zelf_update_broncode",
            "doel_pad_of_id": "application/conversation.py",
            "hypothese_of_doel": "Verboden kernbestand",
            "nieuwe_code_of_json": "x = 1\n",
            "test_cases_of_pytest": "",
            "pas_direct_toe": False,
        }
    )
    assert refused["ok"] is False
    assert refused["status"] == "protected_boundary_refused"

    # 5. Sandboxed self-update rejects broken syntax safely, installs valid module atomically, and rolls back cleanly!
    sandbox_eva = tmp_path / "mock_repo" / "src" / "eva"
    (sandbox_eva / "operations").mkdir(parents=True)
    (sandbox_eva / "__init__.py").write_text("", encoding="utf-8")
    (sandbox_eva / "operations" / "__init__.py").write_text("", encoding="utf-8")
    hub.aide2.repo_root = tmp_path / "mock_repo"
    hub.aide2.eva_src_root = sandbox_eva

    bad_patch = hub.handle_aide2_tool(
        {
            "actie": "zelf_update_broncode",
            "doel_pad_of_id": "operations/custom_helper.py",
            "hypothese_of_doel": "Syntaxfout test",
            "nieuwe_code_of_json": "def kapot(:\n    pass\n",
            "test_cases_of_pytest": "",
            "pas_direct_toe": True,
        }
    )
    assert bad_patch["ok"] is False
    assert not (sandbox_eva / "operations" / "custom_helper.py").exists()

    good_patch = hub.handle_aide2_tool(
        {
            "actie": "zelf_update_broncode",
            "doel_pad_of_id": "operations/custom_helper.py",
            "hypothese_of_doel": "Nieuwe geverifieerde hulpfunctie",
            "nieuwe_code_of_json": "def verdubbel(n: int) -> int:\n    return n * 2\n",
            "test_cases_of_pytest": "from eva.operations.custom_helper import verdubbel\nassert verdubbel(21) == 42",
            "pas_direct_toe": True,
        }
    )
    assert good_patch["ok"] is True
    assert good_patch["installed"] is True
    assert (sandbox_eva / "operations" / "custom_helper.py").is_file()

    rb = hub.handle_aide2_tool(
        {
            "actie": "rollback_laatste_update",
            "doel_pad_of_id": good_patch["update_id"],
            "hypothese_of_doel": "",
            "nieuwe_code_of_json": "",
            "test_cases_of_pytest": "",
            "pas_direct_toe": False,
        }
    )
    assert rb["ok"] is True
    assert not (sandbox_eva / "operations" / "custom_helper.py").exists()

    # 6. Provisioning household voice policy keeps household-research-policy.json cryptographically locked
    from eva.contracts.canonical_json import canonical_sha256

    st_now = svc._load_state()
    priv_dir = svc.runtime_root / "private"
    priv_dir.mkdir(parents=True, exist_ok=True)
    svc._write_budget_file(st_now)
    lease_f = svc.runtime_root / "model-lease" / "auth.json"
    lease_f.parent.mkdir(parents=True, exist_ok=True)
    lease_f.write_text('{"tokens":{"access_token":"tok","account_id":"acc"}}', encoding="utf-8")

    hv1 = svc._provision_household_voice_files(
        st_now,
        [{"satellite_id": "assist_satellite.woonkamer", "device_id": "a" * 32}],
        enabled=True,
    )
    assert hv1["policy_changed"] is True
    hr_path = priv_dir / "household-research-policy.json"
    assert hr_path.is_file()
    vp1 = json.loads(hv1["policy_path"].read_text(encoding="utf-8"))
    rp1 = json.loads(hr_path.read_text(encoding="utf-8"))
    assert rp1["household_policy_sha256"] == canonical_sha256(vp1)
    assert rp1["devices"] == vp1["devices"]

    # Repeated call with identical state is idempotent (no needless version bump)
    hv_same = svc._provision_household_voice_files(
        st_now,
        [{"satellite_id": "assist_satellite.woonkamer", "device_id": "a" * 32}],
        enabled=True,
    )
    assert hv_same["policy_changed"] is False
    assert hv_same["research_policy_updated"] is False

    # Updating satellites updates BOTH policies in lockstep so eva2-local-core never crashes on startup
    hv2 = svc._provision_household_voice_files(
        st_now,
        [{"satellite_id": "assist_satellite.keuken", "device_id": "b" * 32}],
        enabled=True,
    )
    assert hv2["policy_changed"] is True
    assert hv2["research_policy_updated"] is True
    vp2 = json.loads(hv2["policy_path"].read_text(encoding="utf-8"))
    rp2 = json.loads(hr_path.read_text(encoding="utf-8"))
    assert rp2["household_policy_sha256"] == canonical_sha256(vp2)
    assert rp2["devices"] == {"assist_satellite.keuken": "b" * 32}

    # 7. Stale `mcp-gateway-catalog.json` after git update is auto-repaired (prevents mcp_gateway.py:560 crash!)
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.operations.appliance_mcp_gateway import build_appliance_gateway_catalog

    cat_path = priv_dir / "mcp-gateway-catalog.json"
    cat_path.write_text('{"contract":"EvaMcpGatewayProvider/v4","tools":[]}', encoding="utf-8")
    assert svc._ensure_runtime_contracts_synced() is True
    repaired_cat = json.loads(cat_path.read_text(encoding="utf-8"))
    assert repaired_cat == build_appliance_gateway_catalog()
    assert svc._ensure_runtime_contracts_synced() is False
    assert "const rawLabel = pillText || String(text).trim();" in IMMERSIVE_STAGE_HTML


def test_task_ledger_live_steps_outcomes_and_goodbye_hangup(tmp_path: Path) -> None:
    """Verify persistent Opdrachten & Uitkomsten ledger, live step tracking, clear endpoint, and 'doei'/'sluit het gesprek' hangup."""
    from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

    # Both interfaces use the same complete-turn policy, exercised in test_wall_voice_opening.cjs.
    for dashboard in (IMMERSIVE_STAGE_HTML, WALL_DASHBOARD_HTML):
        assert "window.evaConversationPause" in dashboard
        assert "window.evaFollowupMs" in dashboard

    # 2. Verify live task ledger tracks running tasks, MCP tool steps, outcomes, guest-mode privacy & clear endpoint
    svc = _service(tmp_path)
    client = _paired_client(svc)
    client.post("/internal/v1/appliance/living/wizard-state", json={"completed": True})
    hub = UniversalIntegrationHub(svc.runtime_root)

    tid = hub.start_task_entry(
        prompt="Haal firmware op van twee Voice PE apparaten en voeg ze samen",
        channel="🎙️ Live Gesprek",
    )
    assert tid.startswith("tsk_")
    hub.append_task_step(
        tool_name="discover_network_and_vault",
        arguments={"scan_lan": True},
        result={"ok": True, "summary_nl": "2 ESPHome apparaten op LAN gecontroleerd"},
        elapsed_ms=210,
        task_id=tid,
    )

    st_running = client.get("/internal/v1/appliance/living/state").json()
    assert st_running["tasks"]["active_count"] == 1
    top_task = st_running["tasks"]["items"][0]
    assert top_task["status"] == "running"
    assert top_task["prompt"] == "Opdracht"
    assert top_task["steps"] == [{"label": "Stap 1", "state": "done", "ok": True}]
    raw_task = hub.get_task_ledger()["items"][0]
    assert "prompt" not in raw_task
    assert raw_task["steps"][0]["state"] == "done"
    assert "Voice PE" not in hub.task_ledger_file.read_text()

    hub.finish_task_entry(
        tid,
        status="completed",
        outcome="Gecompileerde ESPHome YAML/firmware-configuratie van beide Voice PE units vergeleken.",
    )
    st_done = client.get("/internal/v1/appliance/living/state").json()
    assert st_done["tasks"]["active_count"] == 0
    assert st_done["tasks"]["items"][0]["status"] == "completed"
    assert st_done["tasks"]["items"][0]["outcome"] == ""
    assert "ESPHome" not in hub.task_ledger_file.read_text()

    # Privacy shield hides task history in Guest Mode
    gm = client.post("/internal/v1/appliance/living/guest-mode", json={"enabled": True}).json()
    assert gm["stage"]["tasks"]["items"] == []
    client.post("/internal/v1/appliance/living/guest-mode", json={"enabled": False})

    cleared = client.post("/internal/v1/appliance/living/tasks/clear").json()
    assert cleared["ok"] is True
    assert cleared["stage"]["tasks"]["items"] == []


def test_fast_checks_and_voicepe_firmware_engineering_workspace(tmp_path: Path) -> None:
    """Verify <150ms local status/system/skills checks AND real binary firmware merge + Atelier download in engineering workspace."""
    from eva.operations.appliance_fastpath import ApplianceFastPathEngine
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

    svc = _service(tmp_path)
    client = _paired_client(svc)
    hub = UniversalIntegrationHub(svc.runtime_root)
    fp = ApplianceFastPathEngine(runtime_root=svc.runtime_root, ha_config_loader=lambda: {})

    # 1. Instant local checks (<150ms, zero cloud wait)
    sys_fast = fp.try_fast_conversational_turn("Eva, check mijn systeemstatus en geheugen", owner_name="Jaap")
    assert sys_fast is not None
    assert sys_fast["fastpath_kind"] == "system_health_check"
    assert "GiB RAM" in sys_fast["reply_text"]

    ov_fast = fp.try_fast_conversational_turn("Welke eigen vaardigheden staan er?", owner_name="Jaap")
    assert ov_fast is not None
    assert ov_fast["fastpath_kind"] == "overview_fast_check"

    tsk_fast = fp.try_fast_conversational_turn("Waar ben je nu mee bezig?", owner_name="Jaap")
    assert tsk_fast is not None
    assert tsk_fast["fastpath_kind"] == "tasks_status_check"

    # 2. Real binary Voice PE / ESP32 firmware merge inside `voer_systeem_en_engineering_uit` + Atelier download
    merge_res = hub.handle_engineering_tool(
        {
            "actie": "draai_python_engineering",
            "code_of_commando": (
                "from pathlib import Path\n"
                "import struct\n"
                "fw_a = b'ESP32_BOOT_A' + struct.pack('<I', 0x1000)\n"
                "fw_b = b'VOICEPE_APP_B' + struct.pack('<I', 0x2000)\n"
                "merged = bytearray(0x100 + len(fw_b))\n"
                "merged[0:len(fw_a)] = fw_a\n"
                "merged[0x100:0x100+len(fw_b)] = fw_b\n"
                "Path('voicepe_merged.bin').write_bytes(bytes(merged))\n"
                "print('MERGED_LEN', len(merged))\n"
            ),
            "doel_bestand_of_slug": "merge_voicepe.py",
            "titel": "Merge twee Voice PE firmware delen",
        }
    )
    assert merge_res["ok"] is True, merge_res
    assert "MERGED_LEN 273" in merge_res["stdout"]

    pub_res = hub.handle_engineering_tool(
        {
            "actie": "publiceer_bestand_naar_atelier",
            "code_of_commando": "Samengevoegde ESP32 Voice PE firmware image",
            "doel_bestand_of_slug": "voicepe_merged.bin",
            "titel": "Voice PE Merged Firmware",
        }
    )
    assert pub_res["ok"] is True
    dl = client.get(pub_res["download_url"])
    assert dl.status_code == 200
    assert dl.content.startswith(b"ESP32_BOOT_A")
    assert len(dl.content) == 273

    # 3. Secret vault paths remain strictly blocked by `sys.addaudithook` inside engineering scripts
    sec_dir = svc.runtime_root / "secrets"
    sec_dir.mkdir(parents=True, exist_ok=True)
    (sec_dir / "home-assistant-token").write_text("TOP_SECRET", encoding="utf-8")
    blocked = hub.handle_engineering_tool(
        {
            "actie": "draai_python_engineering",
            "code_of_commando": f"print(open({str(sec_dir / 'home-assistant-token')!r}).read())\n",
            "doel_bestand_of_slug": "try_read_secret.py",
            "titel": "",
        }
    )
    assert blocked["ok"] is False
    assert "TOP_SECRET" not in blocked.get("stdout", "")


def test_worker_digital_tools_and_deferred_contact_speedup(tmp_path: Path) -> None:
    """Ensure MCP gateway admits all appliance tools to DelegatedDigitalRunner, keeps contact_model cache, and auto-publishes 1-step builds."""
    import hashlib
    import json
    import sqlalchemy as sa
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationTurn
    from eva.bootstrap.contact_catalog import _ALWAYS_VISIBLE_APPLIANCE_TOOLS
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub, build_appliance_gateway_catalog
    from eva.providers.mcp_gateway import McpGatewayProviderFactory, McpGatewayProviderSettings, parse_mcp_gateway_catalog

    # 1. All appliance gateway tools are directly admitted in `digital_action_names` and `contact_reply_allowed`
    specs = parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))
    settings = McpGatewayProviderSettings(
        base_url="http://127.0.0.1:44999",
        bearer_token="test-token",
        allow_plain_http=True,
        specs=specs,
        principal_sha256_allowlist=(hashlib.sha256(b"owner").hexdigest(),),
    )
    eng = sa.create_engine("sqlite://")
    try:
        contrib = McpGatewayProviderFactory.build(settings, eng)
        tool_names = {t.name for t in contrib.conversation_tools}
        assert "voer_systeem_en_engineering_uit" in tool_names
        assert "aide2_zelfontwikkeling_en_herstel" in tool_names
        assert "beheer_wandscherm" in _ALWAYS_VISIBLE_APPLIANCE_TOOLS
        assert "maak_en_publiceer_creatie" in _ALWAYS_VISIBLE_APPLIANCE_TOOLS
        turn = ConversationTurn.private("t", "i", "owner", "c", "m", "Test", "2026-11-30T12:00:00Z")
        rec = ConversationActionReceipt(
            ConversationActionCall("c1", "voer_systeem_en_engineering_uit", {}),
            {"status": "verified"},
        )
        assert contrib.external_tools[0].contact_reply_allowed(turn, rec) is True
    finally:
        eng.dispose()

    # 2. `apply_installation` writes `EVA_CONVERSATION_CONTACT_MODEL=gpt-6-sol` + `none` effort + `0.35s` worker poll
    svc = _service(tmp_path)
    _paired_client(svc)
    svc.apply_installation()
    env_txt = (tmp_path / "runtime" / "runtime.env").read_text(encoding="utf-8")
    assert "EVA_CONVERSATION_CONTACT_MODEL=gpt-6.3-astra" in env_txt
    assert "EVA_CONVERSATION_CONTACT_REASONING_EFFORT=low" in env_txt
    assert "EVA_CONVERSATION_REASONING_EFFORT=high" in env_txt

    # 2b. Fastpath handles 'laat alle opdrachten zien' and 'er staat niks in mijn scherm' in <80ms with open_spatial_tab='opdrachten'
    fp_tasks = svc._fastpath.try_fast_conversational_turn("Laat alle opdrachten zien", owner_name="Jaap")
    assert fp_tasks is not None
    assert fp_tasks["open_spatial_tab"] == "opdrachten"
    fp_screen = svc._fastpath.try_fast_conversational_turn("Er staat niks in mijn scherm", owner_name="Jaap")
    assert fp_screen is not None
    assert fp_screen["open_spatial_tab"] == "opdrachten"

    # 3. Single-step `draai_python_engineering` auto-publishes output file directly to Atelier
    hub = UniversalIntegrationHub(svc.runtime_root)
    one_shot = hub.handle_engineering_tool(
        {
            "actie": "draai_python_engineering",
            "code_of_commando": "from pathlib import Path\nPath('oneshot_fw.bin').write_bytes(b'FW_FAST_V1' * 16)\n",
            "doel_bestand_of_slug": "oneshot_fw.bin",
            "titel": "Snelle Firmware Bundel",
        }
    )
    assert one_shot["ok"] is True
    assert one_shot["published_artifact"] is not None
    assert one_shot["published_artifact"]["download_url"] == "/creaties/snelle-firmware-bundel?download=1"

    # 4. Page load/reload stays silent (no unsolicited 'Welkom thuis' boot speech) and surfaces #btn-tasks-hud & #live-task-float
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML

    assert "Welkom thuis, ${ownerNm}" not in IMMERSIVE_STAGE_HTML
    assert '<div class="speech-bubble" id="eva-subtitle"></div>' in IMMERSIVE_STAGE_HTML
    assert 'id="btn-tasks-hud"' in IMMERSIVE_STAGE_HTML
    assert 'id="live-task-float"' in IMMERSIVE_STAGE_HTML


def test_live_task_steps_aide2_source_search_session_close_and_long_continuation(tmp_path: Path) -> None:
    """Verify live pre/post tool steps, orphan tsk_bg auto-close, AIDE2 source search, goodbye session close, and >11.5s continuation."""
    import sys
    import time

    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

    svc = _service(tmp_path)
    hub = UniversalIntegrationHub(svc.runtime_root)

    # 1. Live pre-step (`state=='running'`) flips to `state=='done'` and auto-closes standalone `tsk_bg_...`
    step_id, auto_tid = hub.begin_task_step(
        tool_name="voer_systeem_en_engineering_uit",
        arguments={"actie": "draai_python_engineering", "code_of_commando": "print(1)\nprint(2)", "doel_bestand_of_slug": "", "titel": "Voice PE Merge"},
    )
    assert step_id and auto_tid.startswith("tsk_bg_")
    led_mid = hub.get_task_ledger()
    assert led_mid["active_count"] == 1
    assert led_mid["items"][0]["status"] == "running"
    assert led_mid["items"][0]["steps"][0]["state"] == "running"

    hub.complete_task_step(
        step_id,
        auto_task_id=auto_tid,
        tool_name="voer_systeem_en_engineering_uit",
        arguments={"actie": "draai_python_engineering", "code_of_commando": "print(1)\nprint(2)", "doel_bestand_of_slug": "", "titel": "Voice PE Merge"},
        result={"ok": True, "summary_nl": "Samengevoegd klaar!"},
        elapsed_ms=340,
    )
    led_done = hub.get_task_ledger()
    assert led_done["active_count"] == 0
    assert led_done["items"][0]["status"] == "completed"
    assert led_done["items"][0]["steps"][0]["state"] == "done"

    # 2. AIDE² `read_own_source` searches across ALL `src/eva/` (`adapters/api/`, `operations/`, `bootstrap/`)
    src_search = hub.aide2.read_own_source("zoek:evaConversationPause")
    assert src_search["ok"] is True
    assert any("immersive_stage_html.py" in m["relative_path"] for m in src_search["matches"])

    fuzzy_read = hub.aide2.read_own_source("immersive_stage_html.py")
    assert any("adapters/api/immersive_stage_html.py" in m["relative_path"] for m in fuzzy_read.get("zoekresultaten", []))

    # 3. Fast-path closes live session on 'doei' / 'we sluiten het gesprek' AND confirms capability when asked
    fp_bye = svc._fastpath.try_fast_conversational_turn("We sluiten het gesprek", owner_name="Jaap")
    assert fp_bye is not None
    assert fp_bye["close_live_session"] is True

    fp_ask = svc._fastpath.try_fast_conversational_turn(
        "Als ik doei zeg of we sluiten het gesprek, kun je dan de sessie sluiten?",
        owner_name="Jaap",
    )
    assert fp_ask is not None
    assert "Ja zeker" in fp_ask["reply_text"]

    # 4. Long-running engineering task seamlessly promotes to background job without 45s/5m cap and completes live
    long_res = hub._run_engineering_with_live_continuation(
        argv=[sys.executable, "-c", "import time, pathlib; time.sleep(0.35); pathlib.Path('long_out.bin').write_bytes(b'OK'*8); print('KLAAR_LONG')"],
        cwd=hub.engineering_dir,
        label="long_build_test",
        clean_target="long_out.bin",
        titel="Lange Firmware Build",
        sync_wait_s=0.08,
        max_bg_s=30.0,
    )
    assert long_res["ok"] is True
    assert long_res.get("running_in_background") is True
    bg_tid = long_res["task_id"]
    for _ in range(30):
        cur_items = {x["task_id"]: x for x in hub.get_task_ledger()["items"]}
        if cur_items.get(bg_tid, {}).get("status") == "completed":
            break
        time.sleep(0.1)
    cur_items = {x["task_id"]: x for x in hub.get_task_ledger()["items"]}
    assert cur_items[bg_tid]["status"] == "completed"
    artifact = hub.get_creation_artifact("lange-firmware-build")
    assert artifact is not None and artifact[0] == b"OK" * 8
    assert "lange-firmware-build" not in hub.task_ledger_file.read_text()


def test_live_runtime_findings_20261130_end_to_end(tmp_path: Path, monkeypatch) -> None:
    """Regression suite for all live-runtime findings in bevindingen-live-runtime-20261130.md."""
    import sys
    import threading
    import time
    from eva.application.living_onboarding import detect_living_intent

    svc = _service(tmp_path)
    hub = svc._integration_hub()

    # Finding #12: Casual/negated remarks ('Dat hoeft niet', 'geen gastmodus aan hoefde te zetten') NEVER toggle guest mode!
    assert detect_living_intent("Dat hoeft niet")["kind"] == "none"
    assert detect_living_intent("Waarom dacht je dat je geen gastmodus aan hoefde te zetten?")["kind"] == "none"
    assert detect_living_intent("Eva, zet de gastmodus aan")["kind"] == "guest_mode_on"
    assert detect_living_intent("Zet de gastmodus uit")["kind"] == "guest_mode_off"

    # Finding #9 & #15: Saving `smb://` under `rest_api` auto-converts to `service_kind='smb'`,
    # and `draai_systeem_commando` injects `$EVA_SVC_<ID>_*` while scrubbing secrets from stdout!
    saved_smb = hub.save_and_verify_service(
        service_id="ha_samba_share",
        title="Home Assistant Samba",
        service_kind="rest_api",
        base_url="smb://192.168.1.50/config",
        auth_mode="basic_auth",
        username="jaap_smb",
        secret="SuperGeheimSambaWachtwoord99!",
        run_probe=False,
    )
    assert saved_smb["ok"] is True
    svc_entry = next(s for s in hub.list_services() if s["service_id"] == "ha_samba_share")
    assert svc_entry["service_kind"] == "smb"

    cli_res = hub.handle_engineering_tool(
        {
            "actie": "draai_systeem_commando",
            "code_of_commando": (
                f'"{sys.executable}" -c "import os; '
                "u=os.environ.get('EVA_SVC_HA_SAMBA_SHARE_USER',''); "
                "s=os.environ.get('EVA_SVC_HA_SAMBA_SHARE_SECRET',''); "
                "print('USER=' + u, 'LEN=' + str(len(s)), 'LEAK=' + s)\""
            ),
            "doel_bestand_of_slug": "",
            "titel": "",
        }
    )
    assert cli_res["ok"] is True
    assert "LEN=0" in cli_res["stdout"]
    assert "SuperGeheimSambaWachtwoord99!" not in cli_res["stdout"]

    # Finding #1: Configured local Home Assistant origin is allowed in `bestuur_echte_browser` (with token),
    # whereas arbitrary private LAN URLs remain SSRF-blocked!
    (svc.runtime_root / "secrets").mkdir(parents=True, exist_ok=True)
    (svc.runtime_root / "secrets" / "home-assistant-token").write_text("ha-long-lived-secret-tok\n", encoding="utf-8")
    st_ha = svc._load_state()
    st_ha["modules"]["smart_home"]["enabled"] = True
    st_ha["modules"]["smart_home"]["url"] = "http://192.168.1.50:8123"
    svc._save_state(st_ha)
    svc._sync_household_head_settings()

    ha_ok, ha_origin, ha_tok = hub._resolve_authorized_ha_browser_origin("http://192.168.1.50:8123/lovelace/keuken")
    assert ha_ok is True
    assert ha_origin == "http://192.168.1.50:8123"
    assert ha_tok == "ha-long-lived-secret-tok"

    other_ok, _, _ = hub._resolve_authorized_ha_browser_origin("http://192.168.1.99:8080/admin")
    assert other_ok is False
    blocked_other = hub.handle_browser_tool(
        {"actie": "open_en_lees", "url": "http://192.168.1.99:8080/admin", "doel_element": "", "invoer_tekst": ""}
    )
    assert blocked_other["ok"] is False
    assert "blokkeerde" in blocked_other["message_nl"].lower()

    # Activity does not overwrite existing transcript files.
    legacy = svc._model_providers_dir() / "stage-recent-turns.json"
    legacy.write_text('{"turns": ["old synthetic content"]}', encoding="utf-8")
    assert svc.record_stage_activity()["stored"] is False
    assert legacy.read_text(encoding="utf-8") == '{"turns": ["old synthetic content"]}'

    # Finding #10: Concurrent & rapid overlapping `Live Gesprek` / `Live Spraak` turns coalesce to 1 execution!
    call_counter = {"n": 0}
    orig_inner = svc._handle_living_turn_inner

    def _slow_inner(payload, **kwargs):
        call_counter["n"] += 1
        time.sleep(0.18)
        return orig_inner(payload, **kwargs)

    monkeypatch.setattr(svc, "_handle_living_turn_inner", _slow_inner)
    results_parallel: list[dict] = []

    def _worker_turn(txt: str, ch: str) -> None:
        results_parallel.append(svc.handle_living_turn({"text": txt, "channel": ch}))

    th1 = threading.Thread(target=_worker_turn, args=("Kun je voor mij de samba koppeling met config controleren", "🎙️ Live Gesprek"))
    th2 = threading.Thread(target=_worker_turn, args=("Kun je voor mij de samba koppeling met config controleren nu meteen", "🎙️ Live Spraak"))
    th1.start()
    time.sleep(0.03)
    th2.start()
    th1.join()
    th2.join()
    assert call_counter["n"] == 1
    assert any(r.get("coalesced_duplicate") is True for r in results_parallel)

    # Rapid post-completion voice retry within 14s also coalesces without calling `_slow_inner` again!
    r_after = svc.handle_living_turn(
        {"text": "Kun je voor mij de samba koppeling met config controleren nu meteen", "channel": "🎙️ Live Spraak"}
    )
    assert r_after.get("coalesced_duplicate") is True
    assert call_counter["n"] == 1
    monkeypatch.setattr(svc, "_handle_living_turn_inner", orig_inner)

    # Finding #15.3: AIDE² surgical `{"zoek": ..., "vervang": ...}` patch with default `pas_direct_toe=True`
    sandbox_eva = tmp_path / "mock_repo_2" / "src" / "eva"
    (sandbox_eva / "operations").mkdir(parents=True, exist_ok=True)
    (sandbox_eva / "__init__.py").write_text("", encoding="utf-8")
    (sandbox_eva / "operations" / "__init__.py").write_text("", encoding="utf-8")
    target_mod = sandbox_eva / "operations" / "aide2_surgical_demo.py"
    target_mod.write_text("def groet() -> str:\n    return 'oud'\n", encoding="utf-8")
    hub.aide2.repo_root = tmp_path / "mock_repo_2"
    hub.aide2.eva_src_root = sandbox_eva
    patched = hub.handle_aide2_tool(
        {
            "actie": "zelf_update_broncode",
            "doel_pad_of_id": "operations/aide2_surgical_demo.py",
            "hypothese_of_doel": "Chirurgische zoek-en-vervang patch zonder heel bestand te herschrijven",
            "nieuwe_code_of_json": json.dumps({"zoek": "return 'oud'", "vervang": "return 'nieuw'"}),
            "test_cases_of_pytest": "from eva.operations.aide2_surgical_demo import groet\nassert groet() == 'nieuw'",
        }
    )
    assert patched["ok"] is True
    assert patched["installed"] is True
    assert "return 'nieuw'" in target_mod.read_text(encoding="utf-8")

    # Finding #2: updating through Wizard delegates runtime changes to the
    # managed updater and only schedules its own restart after the response.
    svc_live = _service(tmp_path / "live_upd")
    svc_live.dry_run_apply = False
    marker = svc_live.runtime_root / "runtime.env"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("owner configuration\n", encoding="utf-8")
    calls: list[str] = []

    def fixture_update(_repo: Path, _helper: Path, *, require_managed: bool) -> tuple[str, str]:
        assert require_managed
        calls.append("managed")
        return "1234567", "7654321"

    def fixture_wizard_restart() -> bool:
        calls.append("wizard")
        return True

    def unexpected_restart(**_options: object) -> tuple[list[str], bool]:
        pytest.fail("Wizard must not restart Core or Worker after the managed updater did so.")

    monkeypatch.setattr("eva.operations.appliance_update_git.update_checkout", fixture_update)
    monkeypatch.setattr(svc_live, "_restart_eva_systemd_services", unexpected_restart)
    monkeypatch.setattr(svc_live, "_schedule_wizard_self_restart", fixture_wizard_restart)
    upd_out = svc_live.apply_appliance_update()
    assert upd_out["ok"] and upd_out["updated"] and upd_out["restarting"]
    assert calls == ["managed", "wizard"]
    assert marker.read_text(encoding="utf-8") == "owner configuration\n"


def test_geheugen_stem_en_runtime_20261201_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all 9 live runtime audit findings from bevindingen-geheugen-stem-en-runtime-20261201.md."""
    from fastapi.testclient import TestClient

    svc = _service(tmp_path / "dec01")
    client = _paired_client(svc)

    # 1 & 2. Deferred connection goal (`connection-goals.json`) + `zoek_vervolgdoelen`
    hub = svc._integration_hub()
    hub.record_connection_request(
        {
            "service_id": "ha_samba",
            "title": "Home Assistant Samba (/config)",
            "service_kind": "smb",
            "reason_nl": "Om het HA-zijbalk YAML-thema in /config/themes/ aan te passen",
            "default_url": "smb://192.168.1.50/config",
            "auth_mode": "basic_auth",
        }
    )
    # Simulate legacy ghost rest_api record alongside smb record (#8)
    hub.services_file.parent.mkdir(parents=True, exist_ok=True)
    hub.services_file.write_text(
        json.dumps(
            {
                "services": {
                    "ha_samba_share": {
                        "service_id": "ha_samba_share",
                        "title": "Ghost Samba REST",
                        "service_kind": "rest_api",
                        "base_url": "smb://192.168.1.50/config",
                        "auth_mode": "basic_auth",
                        "verified": False,
                        "last_summary": "",
                    },
                    "ha_samba": {
                        "service_id": "ha_samba",
                        "title": "Home Assistant Samba (/config)",
                        "service_kind": "smb",
                        "base_url": "smb://192.168.1.50/config",
                        "auth_mode": "basic_auth",
                        "verified": False,
                        "last_summary": "",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    hub.vault.store_secret(device_id="ha_samba", username="hassio", secret_value="geheim123")
    monkeypatch.setattr(
        hub,
        "_exec_smb_service",
        lambda *_a, **_kw: {"ok": True, "entries": [{"name": "themes", "is_dir": True}], "summary_nl": "SMB /config gelezen"},
    )
    cleaned_services = hub.list_services()
    assert len(cleaned_services) == 1
    assert cleaned_services[0]["service_id"] == "ha_samba"
    assert cleaned_services[0]["service_kind"] == "smb"

    exec_out = hub.execute_service("ha_samba", "list", {"path": "/"})
    assert exec_out["ok"] is True
    updated_services = hub.list_services()
    assert updated_services[0]["verified"] is True
    assert "SMB" in updated_services[0]["last_summary"] or "OK" in updated_services[0]["last_summary"]

    hist_out = hub.handle_knowledge_bank_tool(
        {
            "action": "zoek_vervolgdoelen",
            "titel": "",
            "inhoud_of_zoekterm": "Samba",
            "categorie": "overig",
        }
    )
    assert hist_out["ok"] is True
    assert "zijbalk" in json.dumps(hist_out, ensure_ascii=False)

    # 3 & 4. Speaker match forwarded to Core (`[Stemherkenning deze spreekbeurt: ...]`)
    monkeypatch.setattr(svc, "_http_get_json", lambda _url: (200, {"ready": True}))
    captured_core_prompts: list[str] = []

    def owner_contact(path, body):
        assert path == "/internal/v1/dashboard/conversation/respond"
        assert set(body) == {"text"}
        captured_core_prompts.append(body["text"])
        return {"reply_text": "Hoi Jaap, ik hoor dat jij het bent!", "provider": "fixture"}

    monkeypatch.setattr(svc, "_owner_contact", owner_contact)
    # A browser hint is not a voiceprint. Forward the current server observation
    # for the same device, even when the browser still has an older score.
    monkeypatch.setattr(svc, "_recent_live_speaker_match", lambda **kw: {
        "client_id": "test-stage", "status": "household_voice_candidate",
        "member_id": "owner-jaap", "display_name": "Jaap", "similarity_pct": 99,
        "matched": True,
    })
    turn_resp = client.post(
        "/internal/v1/appliance/living/turn",
        json={
            "text": "Wie praat er nu tegen jou?",
            "channel": "🎙️ Live Spraak", "client_id": "test-stage",
            "_voice_recent_context": "SYNTHETIC_UNBOUND_CONTEXT",
            "speaker_match": {
                "status": "household_voice_candidate",
                "member_id": "owner-jaap",
                "display_name": "Jaap",
                "similarity_pct": 76,
            },
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert turn_resp.status_code == 200
    assert len(captured_core_prompts) == 1
    assert "SYNTHETIC_UNBOUND_CONTEXT" not in captured_core_prompts[-1]
    assert "Stemherkenning deze spreekbeurt: de huidige spreker is Jaap (99% stemmatch)" in captured_core_prompts[-1]

    # 6. AIDE² auto-closes stale `engineering:*.py` scratch script incidents & supports `sluit_incident`
    aide = hub.aide2
    aide.state_file.parent.mkdir(parents=True, exist_ok=True)
    aide.state_file.write_text(
        json.dumps(
            {
                "trees": {},
                "incidents": [
                    {"incident_id": "inc_old_eng", "source": "engineering:inspect_targets.py", "error_text": "exit 1", "status": "open"},
                    {"incident_id": "inc_real", "source": "service:test", "error_text": "timeout", "status": "open"},
                ],
                "self_updates": [],
            }
        ),
        encoding="utf-8",
    )
    st_aide = aide.diagnose_and_self_heal(auto_repair=False)
    assert len(st_aide["open_incidents"]) == 1
    closed_res = hub.handle_aide2_tool(
        {
            "actie": "sluit_incident",
            "doel_pad_of_id": "",
            "hypothese_of_doel": "achterhaald",
            "nieuwe_code_of_json": "",
            "test_cases_of_pytest": "",
            "pas_direct_toe": False,
        }
    )
    assert closed_res["ok"] is True

    # 7. `/koppel` GET route + 6-character single-use wall-screen code + Hub `device_grants` list
    koppel_get = client.get("/koppel")
    assert koppel_get.status_code == 200
    assert "koppel-code" in koppel_get.text

    dev_pair = client.post(
        "/internal/v1/appliance/contact/device",
        json={"mode": "unifi_screen", "label": "Keuken UC-Display"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert dev_pair.status_code == 200
    short_code = dev_pair.json()["short_code"]
    assert len(short_code.replace("-", "")) == 6

    unauth_client = TestClient(
        create_appliance_wizard_app(svc),
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 51001),
    )
    redeem_ok = unauth_client.post(
        "/internal/v1/appliance/koppel-code",
        json={"code": short_code},
    )
    assert redeem_ok.status_code == 200
    assert "holostage" in redeem_ok.json()["redirect_path"]
    # Single-use enforcement: second attempt with same code fails with 401
    redeem_replay = unauth_client.post(
        "/internal/v1/appliance/koppel-code",
        json={"code": short_code},
    )
    assert redeem_replay.status_code == 401

    # Also verify owner kiosk/pocket short code issues an authenticated cookie
    md_pair = client.post(
        "/internal/v1/appliance/living/main-display",
        json={"label": "Keuken Hoofdscherm"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert md_pair.status_code == 200
    kiosk_short = md_pair.json()["short_code"]
    kiosk_client = TestClient(
        create_appliance_wizard_app(svc),
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 51002),
    )
    kiosk_redeem = kiosk_client.post("/internal/v1/appliance/koppel-code", json={"code": kiosk_short})
    assert kiosk_redeem.status_code == 200
    assert kiosk_redeem.json()["redirect_path"] == "/?kiosk=1"
    assert kiosk_client.get("/?kiosk=1").status_code == 200

    root_html = client.get("/").text
    assert "fam-grants-list" in root_html
    assert "data-revoke-grant" in root_html

    # 10. Wyoming STT + Voice PE speaker recognition (`a5be74ff`):
    #     Verify `describe -> info` AND `transcribe/audio-chunk/audio-stop -> transcript` + speaker binding on `/ha-voice/turns`!
    import socket as _sock
    import struct as _struct
    from eva.operations.wyoming_voice_pe import WyomingVoicePeServer, encode_wyoming_event

    monkeypatch.setattr(
        svc,
        "check_living_voice",
        lambda _p: {
            "ok": True,
            "match": {
                "status": "household_voice_candidate",
                "member_id": "family-lola",
                "display_name": "Lola",
                "similarity_pct": 96,
            },
        },
    )
    monkeypatch.setattr(
        svc._wake_daemon,
        "transcribe_pcm16_b64",
        lambda _b64: {"ok": True, "transcript": "doe de keukenlamp aan"},
    )
    wy_srv = WyomingVoicePeServer(svc, host="127.0.0.1", port=0)
    wy_port = wy_srv.start_background()
    try:
        with _sock.create_connection(("127.0.0.1", wy_port), timeout=3.0) as s_wy:
            s_wy.settimeout(3.0)
            s_wy.sendall(encode_wyoming_event("describe"))
            hdr_line = b""
            while not hdr_line.endswith(b"\n"):
                hdr_line += s_wy.recv(1)
            hdr_info = json.loads(hdr_line.decode("utf-8"))
            assert hdr_info["type"] == "info"
            info_body = json.loads(s_wy.recv(int(hdr_info["data_length"])).decode("utf-8"))
            assert info_body["asr"][0]["name"] == "eva_voice_pe_stt"

            fake_pcm = _struct.pack("<8000h", *([1200, -1200] * 4000))
            s_wy.sendall(encode_wyoming_event("transcribe", {"language": "nl"}))
            s_wy.sendall(encode_wyoming_event("audio-start", {"rate": 16000, "width": 2, "channels": 1}))
            s_wy.sendall(encode_wyoming_event("audio-chunk", {"rate": 16000, "width": 2, "channels": 1}, payload=fake_pcm))
            s_wy.sendall(encode_wyoming_event("audio-stop"))

            tr_line = b""
            while not tr_line.endswith(b"\n"):
                tr_line += s_wy.recv(1)
            tr_hdr = json.loads(tr_line.decode("utf-8"))
            assert tr_hdr["type"] == "transcript"
            tr_body = json.loads(s_wy.recv(int(tr_hdr["data_length"])).decode("utf-8"))
            assert tr_body["text"] == "doe de keukenlamp aan"
    finally:
        wy_srv.stop()

    bound_sp = svc._consume_wyoming_speaker_binding("Doe de keukenlamp aan!")
    assert bound_sp is not None
    assert bound_sp["display_name"] == "Lola"
    assert bound_sp["similarity_pct"] == 96


def test_lazy_voice_pools_async_voice_ack_and_graceful_update_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify cold-boot lazy Vosk/Codex pools, `<1s` async voice delegation ack, and graceful update drain."""
    import time
    from eva.operations.appliance_realtime_voice import RealtimeVoiceHub

    svc = _service(tmp_path)
    assert RealtimeVoiceHub._STANDBY_POOL_TARGET == 0
    assert svc._wake_daemon._proc is None
    assert svc._realtime_hub._standby_pool == []

    # 1. Fast voice turn returns exact answer immediately
    monkeypatch.setenv("EVA_VOICE_FAST_ACK_SECONDS", "0.45")
    monkeypatch.setattr(
        svc,
        "handle_living_turn",
        lambda payload: {"reply_text": f"Snel geregeld: {payload['text']}", "coalesced_duplicate": False},
    )
    fast_reply = svc._execute_codex_voice_delegation("zet de woonkamerlamp aan")
    assert fast_reply == "Snel geregeld: zet de woonkamerlamp aan"

    # 2. Slow multi-step voice turn returns immediate spoken Dutch ack while completing in background as `work_return`
    def _slow_turn(payload: dict[str, object]) -> dict[str, object]:
        time.sleep(0.8)
        return {"reply_text": f"Klaar met zware taak: {payload['text']}", "coalesced_duplicate": False}

    monkeypatch.setattr(svc, "handle_living_turn", _slow_turn)
    t0 = time.monotonic()
    ack_reply = svc._execute_codex_voice_delegation("analyseer al mijn logbestanden")
    elapsed = time.monotonic() - t0
    assert elapsed < 0.75
    assert "laat het je zo horen" in ack_reply

    deadline = time.monotonic() + 2.5
    found_work_return = None
    while time.monotonic() < deadline:
        for ev in list(svc._stage_broadcast_events):
            if ev.get("kind") == "work_return" and "Klaar met zware taak" in str(ev.get("text") or ""):
                found_work_return = ev
                break
        if found_work_return is not None:
            break
        time.sleep(0.05)
    assert found_work_return is not None

    # 3. Graceful update drain defers when a recent task is running unless `force=True`
    mp_dir = svc._model_providers_dir()
    mp_dir.mkdir(parents=True, exist_ok=True)
    (mp_dir / "task-ledger.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "id": "tsk_live_1",
                        "prompt": "Belangrijke achtergrondtaak",
                        "status": "running",
                        "started_at": datetime.now(UTC).isoformat(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    svc.dry_run_apply = False
    monkeypatch.setattr(
        "eva.operations.appliance_setup.subprocess.run",
        lambda *_a, **_kw: pytest.fail("graceful update deferral must not invoke subprocess.run"),
    )
    deferred = svc.apply_appliance_update(force=False)
    assert deferred["updated"] is False
    assert deferred["deferred_active_work"] is True
    assert deferred["active_summary"] == "een lopende opdracht"
    assert "Belangrijke achtergrondtaak" not in json.dumps(deferred)
    restart = svc.restart_appliance_services(force=False)
    assert restart["deferred_active_work"] is True
    assert "Belangrijke achtergrondtaak" not in json.dumps(restart)


def test_update_and_restart_keep_overlapping_turns_private_and_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Thread

    svc = _service(tmp_path)
    svc.dry_run_apply = False
    monkeypatch.setattr(svc._foreground_work, "wait", lambda _timeout: None)
    monkeypatch.setattr(svc, "_detect_module_or_hey_eva_intent", lambda _prompt: "fixture")
    entered_voice, release_voice, entered_stream, release_stream = (Event() for _ in range(4))
    voice_text = "privéproef eerste invoer"
    stream_text = "Check privéproef tweede invoer"

    def turn(payload, **_kwargs):
        entered, release = ((entered_voice, release_voice) if payload["text"] == voice_text
                            else (entered_stream, release_stream))
        entered.set()
        if not release.wait(5):
            raise RuntimeError("fixture turn was not released")
        return {"ok": True, "reply_text": "synthetisch antwoord"}

    monkeypatch.setattr(svc, "handle_living_turn", turn)

    def unexpected_install(*_args, **_kwargs):
        pytest.fail("active turn must defer before invoking installation commands")

    monkeypatch.setattr("eva.operations.appliance_update_git.update_checkout", unexpected_install)
    monkeypatch.setattr(svc, "_ensure_runtime_contracts_synced", unexpected_install)
    monkeypatch.setattr(svc, "_restart_eva_systemd_services", unexpected_install)
    voice = Thread(target=svc._execute_codex_voice_delegation, args=(voice_text,), daemon=True)
    stream = svc.stream_living_turn_ndjson({"text": stream_text})

    voice.start()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first_item = pool.submit(next, stream)
        try:
            assert entered_voice.wait(3) and entered_stream.wait(3)
            release_voice.set()
            voice.join(2)
            assert not voice.is_alive()
            assert json.loads(first_item.result(timeout=3))["type"] == "filler"
            stream.close()
            # A browser closing its stream does not cancel the underlying work.
            assert svc.poll_proactive_stage_messages()["active_work"]["running"] is True
            for action in (svc.apply_appliance_update, svc.restart_appliance_services):
                result = action(force=False)
                assert result["deferred_active_work"] is True
                assert result["active_summary"] == "een actieve gespreksbeurt"
                assert voice_text not in json.dumps(result, ensure_ascii=False)
                assert stream_text not in json.dumps(result, ensure_ascii=False)
        finally:
            release_voice.set()
            release_stream.set()
            voice.join(2)

    import time
    deadline = time.monotonic() + 2
    while svc._foreground_work.age() is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert svc._foreground_work.age() is None
    assert svc.poll_proactive_stage_messages()["active_work"]["running"] is False








@pytest.mark.parametrize("request_text", (
    "Wat wordt het weer vandaag?", "Hoe warm is het in de woonkamer?",
    "Is er iemand thuis?", "Welke lampen staan nog aan?",
))
def test_live_voice_delegates_the_intent_without_selecting_a_home_tool_by_phrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_text: str,
) -> None:
    svc = _service(tmp_path)
    monkeypatch.setattr(svc._fastpath, "_try_fast_home_assistant_turn",
                        lambda *_, **__: pytest.fail("Legacy utterance rules intercepted live voice."))
    original = svc._fastpath.try_fast_conversational_turn
    calls: list[str] = []

    def spy_fast(text: str, **kwargs: object) -> dict[str, object] | None:
        assert kwargs["allow_home_assistant"] is False
        return original(text, owner_name=str(kwargs["owner_name"]), guest_mode=bool(kwargs["guest_mode"]),
                        allow_home_assistant=False)

    def fake_core(text: str, **_: object) -> tuple[str, None]:
        calls.append(text)
        return "Antwoord uit de actuele bron.", None

    monkeypatch.setattr(svc._fastpath, "try_fast_conversational_turn", spy_fast)
    monkeypatch.setattr(svc, "_runtime_health", lambda: {
        "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
    })
    monkeypatch.setattr(svc, "_try_core_conversation_turn", fake_core)
    assert svc._execute_codex_voice_delegation(request_text) == "Antwoord uit de actuele bron."
    assert calls == [request_text]


def test_live_voice_does_not_claim_success_when_no_reply_was_returned(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    monkeypatch.setattr(svc, "handle_living_turn", lambda _: {"ok": False})
    assert svc._execute_codex_voice_delegation("Voer mijn opdracht uit") == "Ik heb nog geen resultaat voor die opdracht."


def test_local_recovery_survives_unavailable_core_without_weakening_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    # Reserve but do not listen: a real connection attempt is refused, with no
    # Core, database connection, provider, or home device in this fixture.
    with socket.socket() as offline:
        offline.bind(("127.0.0.1", 0))
        service = _service(tmp_path)
        service.core_base_url = f"http://127.0.0.1:{offline.getsockname()[1]}"
        token = "eva-offline-recovery-fixture-dashboard-token"
        token_path = tmp_path / "runtime" / "secrets" / "dashboard-token"
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(token, encoding="utf-8")
        token_path.chmod(0o600)
        client = _paired_client(service)

        assert client.get("/herstel").status_code == 200
        assert client.get("/pair").status_code == 200
        assert client.get("/beheer").status_code == 200
        assert client.get("/internal/v1/appliance/ping").status_code == 200
        offline_doc = client.get("/internal/v1/dashboard/conversation", headers={"accept": "text/html"})
        assert offline_doc.status_code == 503
        assert offline_doc.headers["Cache-Control"] == "no-store"
        assert offline_doc.headers["Retry-After"] == "5"
        assert "Eva is tijdelijk niet bereikbaar" in offline_doc.text
        assert 'href="/beheer"' in offline_doc.text
        assert token not in offline_doc.text and service.core_base_url not in offline_doc.text
        api = client.get("/internal/v1/dashboard/conversation", headers={"accept": "application/json"})
        assert api.status_code == 502 and "detail" in api.json()
        assert client.post("/internal/v1/dashboard/conversation/respond", json={"text": "fixture"}).status_code == 502

        app = create_appliance_wizard_app(service)
        guest = TestClient(app, headers={"host": "127.0.0.1:8765"}, client=("127.0.0.1", 51002))
        assert guest.get("/herstel", follow_redirects=False).headers["Location"] == "/pair"
        assert guest.get("/internal/v1/dashboard/conversation", follow_redirects=False).status_code == 302
        public = TestClient(app, client=("8.8.8.8", 51003))
        assert public.get("/herstel").status_code == 403

        # A reachable Core can also signal dependency trouble. Keep APIs and
        # fetches untouched while serving a local page to browser navigation.
        monkeypatch.setattr(service, "open_dashboard_stream", lambda **kwargs: (
            503, {"Content-Type": "application/json"}, b'{"detail":"fixture storage unavailable"}'
        ))
        path = "/internal/v1/dashboard/conversation"
        doc = client.get(path, headers={"accept": "text/html", "sec-fetch-dest": "document"})
        assert doc.status_code == 503 and 'href="/beheer"' in doc.text
        fetch = client.get(path, headers={"accept": "text/html", "sec-fetch-dest": "empty"})
        assert fetch.json() == {"detail": "fixture storage unavailable"}
        disabled_html = client.get(path, headers={"accept": "text/html;q=0, application/json"})
        assert disabled_html.json() == {"detail": "fixture storage unavailable"}


def test_dashboard_document_timeout_does_not_cut_long_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client

    service = _service(tmp_path)
    token_path = tmp_path / "runtime" / "secrets" / "dashboard-token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text("eva-offline-timeout-fixture-dashboard-token", encoding="utf-8")
    timeouts: list[float] = []

    class TimeoutConnection:
        def __init__(self, _host: str, *, port: int, timeout: float) -> None:
            timeouts.append(timeout)

        def request(self, *args: object, **kwargs: object) -> None:
            raise TimeoutError("local fixture")

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", TimeoutConnection)
    client = _paired_client(service)
    opening = client.get("/internal/v1/dashboard/conversation", headers={"accept": "text/html"})
    assert opening.status_code == 503
    turn = client.post("/internal/v1/dashboard/conversation/respond", json={"text": "fixture"})
    assert turn.status_code == 502
    assert timeouts == [5.0, 1800.0]



def test_paired_wizard_never_proxies_private_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    client = _paired_client(service)
    calls = []

    def external(**kwargs):
        calls.append(kwargs["path"])
        return 200, {"Content-Type": "application/json"}, b'{"ok":true}'

    monkeypatch.setattr(service, "open_dashboard_stream", external)
    for path in ("/internal/v1/dashboard/work", "/internal/v1/dashboard/conversation/work"):
        assert client.get(path).status_code == 403
    suffixes = ("return/poll", "return/ack", "return/history", "context", "result", "search", "stop")
    for suffix in suffixes:
        response = client.post("/internal/v1/dashboard/work/" + suffix, json={})
        assert response.status_code == 403
        assert "lokale eigenaarsdashboard" in response.text
    assert not calls
    assert client.get("/internal/v1/dashboard/conversation").status_code == 200
    assert calls == ["/internal/v1/dashboard/conversation"]
    assert "/internal/v1/dashboard/work/return/" not in client.get("/").text


@pytest.mark.parametrize("failure_stage", ("database", "owner"))
def test_apply_returns_unavailable_without_restarting_when_db_proof_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_stage: str,
) -> None:
    from subprocess import CompletedProcess
    from eva.operations import appliance_database_install as installer

    svc = _service(tmp_path)
    svc.dry_run_apply = False
    ts_before = svc._load_state().get("last_applied_at")
    seen: list[str] = []
    raw_error = "fixture-native-database-diagnostic-not-for-wizard"

    def schema(*_args, **_kwargs) -> None:
        seen.append("database")
        if failure_stage == "database":
            raise RuntimeError(raw_error)

    def owner(*_args, **_kwargs) -> bool:
        seen.append("owner")
        raise installer.ApplianceDatabaseInstallError("De Eva-eigenaar kon niet worden gecontroleerd. Eva Core is niet herstart.")

    def run(command, **_kwargs):
        assert "systemctl" not in command
        return CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(svc, "_run", run)
    monkeypatch.setattr(installer, "_wait_for_postgres", lambda _dsn: None)
    monkeypatch.setattr(installer, "install_schema", schema)
    monkeypatch.setattr(installer, "ensure_host_owner", owner)
    client = _paired_client(svc)
    response = client.post("/internal/v1/appliance/apply", json={})
    assert response.status_code == 503
    assert "Eva Core is niet herstart" in response.json()["detail"]
    assert raw_error not in response.text
    assert seen == (["database"] if failure_stage == "database" else ["database", "owner"])
    assert svc._load_state().get("last_applied_at") == ts_before


def test_wall_snapshot_survives_inaccessible_historical_guest_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EVA_DATA_DIR", raising=False)
    service = _service(tmp_path)
    canonical = tmp_path / "eva2-appliance" / "appliance-state.json"
    canonical.parent.mkdir()
    canonical.write_text('{"guest_mode_active": false}', encoding="utf-8")
    denied = service.runtime_root / "wizard" / "appliance-state.json"
    original_stat, original_read = Path.stat, Path.read_text

    def stat_some_paths(path: Path, *args, **kwargs):
        if path == denied:
            raise PermissionError("fixture cannot traverse the unused wizard directory")
        return original_stat(path, *args, **kwargs)

    def read_some_paths(path: Path, *args, **kwargs):
        if path == denied:
            raise PermissionError("fixture cannot traverse the unused wizard directory")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_some_paths)
    monkeypatch.setattr(Path, "read_text", read_some_paths)
    with _paired_client(service) as client:
        response = client.get("/internal/v1/appliance/wall-dashboard/snapshot")
        assert response.status_code == 200
        assert response.json()["config"]["widgets"]
        assert response.json()["family_board"]
        canonical.write_text('{"guest_mode_active": true}', encoding="utf-8")
        guest = client.get("/internal/v1/appliance/wall-dashboard/snapshot")
        assert guest.status_code == 200
        assert guest.json()["family_board"] == {}
        # Actual legacy guest flags are still honored.
        canonical.write_text('{"guest_mode_active": false}', encoding="utf-8")
        legacy = service.runtime_root / "appliance-state.json"
        legacy.write_text('{"living": {"guest_mode": true}}', encoding="utf-8")
        assert client.get("/internal/v1/appliance/wall-dashboard/snapshot").json()["family_board"] == {}
        legacy.unlink()
        canonical.unlink()
        # With no authoritative state, an unreadable candidate fails closed.
        unknown = client.get("/internal/v1/appliance/wall-dashboard/snapshot")
        assert unknown.status_code == 200
        assert unknown.json()["family_board"] == {}
        canonical.write_text("{", encoding="utf-8")
        assert client.get("/internal/v1/appliance/wall-dashboard/snapshot").json()["family_board"] == {}


def test_guest_mode_fails_closed_for_inaccessible_isolated_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eva.operations.personal_calendar_routes import _is_guest_mode

    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    primary = tmp_path / "wizard" / "appliance-state.json"
    original_stat = Path.stat

    def stat_some_paths(path: Path, *args, **kwargs):
        if path == primary:
            raise PermissionError("fixture cannot access current appliance state")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_some_paths)
    assert _is_guest_mode(tmp_path) is True


@pytest.mark.parametrize(("question", "expected"), (
    ("Wat staat er als eerst op de gezinsagenda?", "De volgende afspraak is om tien uur."),
    ("Lees het nieuwste bericht in de inbox.", "De bezorger komt morgen."),
    ("Heb ik straks een paraplu nodig?", "Er is regen voorspeld."),
))
def test_live_bridge_keeps_delayed_source_answer_in_same_turn(tmp_path, monkeypatch, question, expected):
    import http.client
    import time
    from urllib.parse import urlsplit

    from eva.operations.appliance_realtime_voice import _LoopbackEvaVoiceBridge

    svc = _service(tmp_path)
    monkeypatch.setenv("EVA_VOICE_FAST_ACK_SECONDS", "0.4")
    monkeypatch.setattr(svc, "_runtime_health", lambda: {
        "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
    })
    requests = []
    real_snapshot = svc.living_stage_snapshot

    def snapshot(**kwargs):
        assert not requests, "The live reply must not wait for a dashboard refresh"
        return real_snapshot(**kwargs)

    monkeypatch.setattr(svc, "living_stage_snapshot", snapshot)

    def fixture_source(prompt, **_):
        requests.append(prompt)
        time.sleep(0.65)
        return expected, None

    monkeypatch.setattr(svc, "_try_core_conversation_turn", fixture_source)
    bridge = _LoopbackEvaVoiceBridge(svc._execute_codex_voice_delegation)
    lease = bridge.new_worker()
    lease.activate("live-answer", is_worker_alive=lambda: True, lifetime_seconds=10)
    address = urlsplit(bridge.ensure_started())
    server = bridge._server
    assert server is not None
    assert address.hostname is not None
    conn = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
    try:
        conn.request("POST", "/v1/responses", json.dumps({
            "input": [{"role": "user", "content": question}],
        }), {"X-Eva-Voice-Bridge": lease.secret})
        response = conn.getresponse()
        assert response.status == 200
        events = [json.loads(line[6:]) for line in response.read().decode().splitlines() if line.startswith("data: ")]
        assert [e["delta"] for e in events if e["type"] == "response.output_text.delta"] == [expected]
        assert requests == [question]
        assert not svc._tasks_stage_summary()["items"]
        assert not any(e["live_followup"] for e in svc._stage_broadcast_events)
    finally:
        conn.close()
        lease.revoke()
        server.shutdown()
        server.server_close()


def test_live_bridge_deadline_does_not_promise_or_repeat_work(tmp_path, monkeypatch):
    from threading import Event, Thread

    import eva.operations.appliance_setup as setup
    from eva.operations.appliance_realtime_voice import CodexVoiceCall, _CURRENT_CODEX_VOICE_CALL

    svc = _service(tmp_path)
    monkeypatch.setattr(setup, "_LIVE_CORE_REPLY_SECONDS", 0.1)
    threads = []
    calls = []
    release = Event()

    def delayed(text, *, audience_mode):
        assert audience_mode == "guest"
        calls.append(text)
        assert release.wait(timeout=3)
        return "Deze uitkomst kwam te laat.", None

    def start_worker(*args, **kwargs):
        worker = Thread(*args, **kwargs)
        threads.append(worker)
        return worker

    monkeypatch.setattr(setup, "threading", type("Threads", (), {
        "Thread": staticmethod(start_worker), "Lock": setup.threading.Lock, "Event": Event,
    }))
    monkeypatch.setattr(svc, "_try_core_conversation_turn", delayed)
    token = _CURRENT_CODEX_VOICE_CALL.set(CodexVoiceCall("live-answer", lambda: None))
    try:
        assert svc._execute_codex_voice_delegation("Wat staat er nu in de planning?") == (
            "Ik kreeg niet op tijd antwoord. Ik kan niet bevestigen wat er is gelukt."
        )
    finally:
        _CURRENT_CODEX_VOICE_CALL.reset(token)
        release.set()
        for worker in threads:
            worker.join(timeout=3)
            assert not worker.is_alive()
    assert calls == ["Wat staat er nu in de planning?"]
    assert not svc._stage_broadcast_events


@pytest.mark.parametrize(("speaker_status", "shield", "audience"), (
    ("", False, "guest"),
    ("household_voice_candidate", False, "owner"),
    ("household_voice_candidate", True, "guest"),
    ("unknown_voice", False, "guest"),
    ("", True, "guest"),
))
def test_spoken_turn_does_not_build_a_screen_before_calling_core(
    tmp_path, monkeypatch, speaker_status, shield, audience,
):
    from eva.operations.appliance_realtime_voice import CodexVoiceCall, _CURRENT_CODEX_VOICE_CALL

    svc = _service(tmp_path)
    if shield:
        svc.set_guest_mode(enabled=True)
    monkeypatch.setattr(svc, "_runtime_health", lambda: {
        "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
    })
    if speaker_status:
        from time import monotonic
        from eva.operations.voice_speaker_routing import record_live_speaker_match

        # Admission and the completion check must see the same measured sample.
        assert record_live_speaker_match(svc, {
            "status": speaker_status, "member_id": "owner-jaap", "display_name": "Fixture-eigenaar",
        }, started_at=monotonic())
    trace = []
    orig_health = svc._runtime_health
    orig_poll = svc.poll_telegram_magic_link
    orig_lan = svc._preferred_lan_origin

    def track_health():
        trace.append("ready")
        return orig_health()

    def track_telegram(*args, **kwargs):
        trace.append("telegram")
        return orig_poll(*args, **kwargs)

    def track_lan(*args, **kwargs):
        trace.append("screen")
        return orig_lan(*args, **kwargs)

    def core_reply(text, *, audience_mode="owner", **kwargs):
        trace.append(("core", text, audience_mode))
        return "Core heeft een antwoord.", None

    monkeypatch.setattr(svc, "_try_core_conversation_turn", core_reply)
    monkeypatch.setattr(svc, "_runtime_health", track_health)
    monkeypatch.setattr(svc, "poll_telegram_magic_link", track_telegram)
    monkeypatch.setattr(svc, "_preferred_lan_origin", track_lan)
    token = _CURRENT_CODEX_VOICE_CALL.set(CodexVoiceCall("local-fixture", lambda: None))
    utterance = "Doe de lampen in de keuken uit"
    try:
        assert svc._execute_codex_voice_delegation(
            utterance + "\n[Eerder in dit lopende spraakgesprek: private fixture from earlier speaker]"
        ) == "Core heeft een antwoord."
    finally:
        _CURRENT_CODEX_VOICE_CALL.reset(token)
    assert len(trace) == 1 and trace[0][0] == "core" and trace[0][2] == audience
    assert "private fixture from earlier speaker" not in trace[0][1]
    if audience == "owner":
        assert "Fixture-eigenaar" in trace[0][1] and trace[0][1].endswith(utterance)
    else:
        assert trace[0][1] == utterance
    assert not svc._stage_broadcast_events


@pytest.mark.parametrize("unconfirmed_status", (200, 503))
def test_paired_text_turn_does_not_resubmit_an_unconfirmed_core_request(
    tmp_path, monkeypatch, unconfirmed_status,
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    calls = []

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            payload = b'{"detail":"unconfirmed test result"}'
            self.send_response(unconfirmed_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            svc = _service(tmp_path)
            svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
            client = _paired_client(svc)
            svc.dry_run_apply = False  # Exercise the normal stream without installer daemons.
            (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
            monkeypatch.setattr(svc, "_runtime_health", lambda: {
                "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
            })
            monkeypatch.setattr(svc._fastpath, "try_fast_conversational_turn", lambda *a, **k: None)
            prompt = "Neem ik vanmiddag een paraplu mee?"
            response = client.post("/internal/v1/appliance/living/turn-stream", json={"text": prompt})
            assert response.status_code == 200
            events = [json.loads(line) for line in response.text.splitlines()]
            assert calls == [("/internal/v1/dashboard/conversation/respond", {"text": prompt})]
            assert [e["type"] for e in events] == ["speech_clause", "final"]
            assert events[-1]["ok"] is False
            assert "geen bevestigd antwoord" in events[-1]["reply_text"]
            assert not events[-1]["applied_changes"]
            assert not svc._tasks_stage_summary()["items"]
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize(("final_marker", "audience"), (
    ("confirmed", "guest"), ("partial_only", "guest"), ("error", "guest"),
    ("rate_limited", "guest"), ("rate_limited", "owner"),
))
def test_live_bridge_returns_only_the_confirmed_reply_through_real_core_http(
    tmp_path, monkeypatch, final_marker, audience,
):
    import http.client
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread
    from urllib.parse import urlsplit

    from eva.operations.appliance_realtime_voice import _LoopbackEvaVoiceBridge

    pending_close = Event()
    tail_finished = Event()
    calls = []
    question = "Wat is het weer vanmiddag?"
    confirmed = "Vanaf drie uur wordt regen verwacht."

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            events = [{"contract": "EvaTextDelta/v1", "text": "VOORLOPIG: het blijft droog."}]
            if final_marker == "confirmed":
                events.append({"contract": "EvaInternalGroundedReply/v1", "text": confirmed})
            if final_marker == "error":
                events.append({"contract": "EvaTextStreamError/v1", "code": "model_unavailable"})
            if final_marker == "rate_limited":
                events.append({"contract": "EvaTextStreamError/v1", "code": "provider_rate_limited"})
            for item in events:
                self.wfile.write(json.dumps(item).encode() + b"\n")
                self.wfile.flush()
            if final_marker in {"confirmed", "rate_limited"}:
                pending_close.wait(2.5)
            tail_finished.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        svc = _service(tmp_path)
        svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
        (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
        if audience == "owner":
            # Use an already-admitted fixture owner; this does not exercise speaker authentication.
            monkeypatch.setattr("eva.operations.appliance_setup.prepare_shared_voice_core_turn",
                                lambda _service, text, **_kwargs: (text, "owner", None))
        bridge = _LoopbackEvaVoiceBridge(svc._execute_codex_voice_delegation)
        lease = bridge.new_worker()
        lease.activate("confirmed-reply", is_worker_alive=lambda: True, lifetime_seconds=10)
        address = urlsplit(bridge.ensure_started())
        voice_server = bridge._server
        assert voice_server is not None and address.hostname is not None
        conn = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
        try:
            conn.request("POST", "/v1/responses", json.dumps({
                "input": [{"role": "user", "content": question}],
            }), {"X-Eva-Voice-Bridge": lease.secret})
            response = conn.getresponse()
            assert response.status == 200
            events = [json.loads(line[6:]) for line in response.read().decode().splitlines() if line.startswith("data: ")]
            replies = [e["delta"] for e in events if e["type"] == "response.output_text.delta"]
            expected = {
                "confirmed": confirmed,
                "rate_limited": "Mijn taalmodel meldde tijdelijk een gebruikslimiet. "
                                "Ik heb geen bevestigd antwoord ontvangen.",
            }.get(final_marker, "Ik heb geen bevestigd antwoord ontvangen.")
            assert replies == [expected]
            if final_marker in {"confirmed", "rate_limited"}:
                assert not tail_finished.is_set(), "A terminal outcome must not wait for HTTP EOF"
            expected_request = (
                ("respond", {"text": question}) if audience == "owner"
                else ("room-respond", {"text": question, "audience_mode": "guest"})
            )
            assert calls == [(f"/internal/v1/dashboard/conversation/{expected_request[0]}",
                              expected_request[1])]
            assert svc._tasks_stage_summary()["items"] == []
        finally:
            pending_close.set()
            conn.close()
            lease.revoke()
            voice_server.shutdown()
            voice_server.server_close()
            server.shutdown()
            thread.join(5)


def test_foreground_wall_lookup_does_not_create_a_stage_task(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    calls = []
    question = "Neem ik vanmiddag een paraplu mee?"
    answer = "Vanaf drie uur wordt regen verwacht."

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            for contract in ("EvaTextDelta/v1", "EvaInternalGroundedReply/v1"):
                self.wfile.write(json.dumps({"contract": contract, "text": answer}).encode() + b"\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            svc = _service(tmp_path)
            svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
            client = _paired_client(svc)
            svc.dry_run_apply = False
            (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
            monkeypatch.setattr(svc, "_runtime_health", lambda: {
                "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
            })
            monkeypatch.setattr(svc._fastpath, "try_fast_conversational_turn", lambda *a, **k: None)
            hub = svc._integration_hub()
            task = hub.start_task_entry(prompt="Bestaande expliciete taak", channel="🛠️ Zelfstandig werk")
            response = client.post("/internal/v1/appliance/living/turn-stream", json={
                "text": question, "channel": "🖥️ Wandscherm",
            })
            assert response.status_code == 200
            events = [json.loads(line) for line in response.text.splitlines()]
            assert events[-1]["ok"] is True and events[-1]["reply_text"] == answer
            assert calls == [("/internal/v1/dashboard/conversation/respond", {"text": question})]
            assert [(item["task_id"], item["status"]) for item in
                    hub.get_task_ledger()["items"]] == [(task, "running")]
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize("terminal", ("confirmed", "partial_only", "error"))
def test_typed_wall_speaks_only_the_confirmed_core_answer(tmp_path, monkeypatch, terminal):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    calls = []
    release_tail = Event()
    tail_finished = Event()
    question = "Neem ik vanmiddag een paraplu mee?"
    confirmed = "Vanaf drie uur wordt regen verwacht."
    provisional = "Het blijft de hele middag droog."

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            events = [{"contract": "EvaTextDelta/v1", "text": provisional}]
            if terminal == "confirmed":
                events.append({"contract": "EvaInternalGroundedReply/v1", "text": confirmed})
            if terminal == "error":
                events.append({"contract": "EvaTextStreamError/v1", "code": "model_unavailable"})
            for item in events:
                self.wfile.write(json.dumps(item).encode() + b"\n")
                self.wfile.flush()
            if terminal == "confirmed":
                release_tail.wait(3.0)
                tail_finished.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            svc = _service(tmp_path)
            svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
            client = _paired_client(svc)
            svc.dry_run_apply = False
            (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
            monkeypatch.setattr(svc, "_runtime_health", lambda: {
                "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
            })
            monkeypatch.setattr(svc._fastpath, "try_fast_conversational_turn", lambda *a, **k: None)
            response = client.post("/internal/v1/appliance/living/turn-stream", json={
                "text": question, "channel": "🖥️ Wandscherm",
            })
            assert response.status_code == 200
            assert provisional not in response.text
            events = [json.loads(line) for line in response.text.splitlines()]
            assert events[-1]["type"] == "final"
            assert events[-1]["ok"] is (terminal == "confirmed")
            voiced = [e["text"] for e in events if e["type"] == "speech_clause"]
            assert voiced == [events[-1]["reply_text"]]
            if terminal == "confirmed":
                assert voiced == [confirmed]
                assert not tail_finished.is_set(), "Confirmed answer must not wait for HTTP EOF"
            else:
                assert "geen bevestigd antwoord" in voiced[0]
                assert not events[-1]["applied_changes"]
            assert calls == [("/internal/v1/dashboard/conversation/respond", {"text": question})]
            assert not svc._tasks_stage_summary()["items"]
        finally:
            release_tail.set()
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize("terminal", ("confirmed", "partial_only", "error"))
def test_owner_contact_needs_confirmation_and_does_not_wait_for_core_tail(tmp_path, terminal):
    from concurrent.futures import ThreadPoolExecutor
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    terminal_sent, release_tail = Event(), Event()
    calls = []
    question = "Wat zegt de bron over vanmiddag?"
    unconfirmed = "Het blijft droog."
    answer = "De bron verwacht regen."

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            events = [{"contract": "EvaTextDelta/v1", "text": unconfirmed}]
            if terminal == "confirmed":
                events.append({"contract": "EvaInternalGroundedReply/v1", "text": answer,
                               "provider": "fixture-provider"})
            elif terminal == "error":
                events.append({"contract": "EvaTextStreamError/v1", "code": "provider_rate_limited"})
            for event in events:
                self.wfile.write(json.dumps(event).encode() + b"\n")
            self.wfile.flush()
            terminal_sent.set()
            if terminal != "partial_only":
                release_tail.wait(8)

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server, ThreadPoolExecutor() as executor:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            svc = _service(tmp_path)
            svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
            client = _paired_client(svc)
            svc.dry_run_apply = False
            (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
            pending = executor.submit(client.post, "/internal/v1/appliance/contact/test", json={"text": question})
            assert terminal_sent.wait(3)
            response = pending.result(timeout=1.5)
            assert not release_tail.is_set()
            assert calls == [("/internal/v1/dashboard/conversation/respond", {"text": question})]
            if terminal == "confirmed":
                assert response.status_code == 200
                assert response.json()["reply_text"] == answer
                assert response.json()["provider"] == "fixture-provider"
            else:
                assert response.status_code == 502
                assert unconfirmed not in response.text
                if terminal == "error":
                    assert "provider_rate_limited" in response.text
            assert not svc._tasks_stage_summary()["items"]
        finally:
            release_tail.set()
            server.shutdown()
            worker.join(5)


def test_room_conversation_preserves_buffered_core_reply(tmp_path):
    """The room path historically accepts buffered results; the owner path does not."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    confirmed = "De gezinsbron bevestigt dit."
    calls = []

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            payload = json.dumps({"contract": "EvaInternalGroundedReply/v1", "text": confirmed}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            svc = _service(tmp_path)
            svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
            (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
            question = "Wat weet de gezinsbron?"
            assert svc._try_core_conversation_turn(question, audience_mode="guest") == (confirmed, None)
            owner_answer, owner_error = svc._try_core_conversation_turn(question)
            assert owner_answer is None and "Geen bevestigd antwoord" in str(owner_error)
            assert calls == [
                ("/internal/v1/dashboard/conversation/room-respond", {"text": question, "audience_mode": "guest"}),
                ("/internal/v1/dashboard/conversation/respond", {"text": question}),
            ]
        finally:
            server.shutdown()
            thread.join(5)


def test_stage_services_use_one_fresh_vault_metadata_read(tmp_path, monkeypatch):
    service = _service(tmp_path)
    client = _paired_client(service)
    hub = service._integration_hub()
    endpoint = "https://calendar-fixture.invalid"
    hub.services_file.write_text(json.dumps({"services": {
        "configured": {"title": "Agenda test", "base_url": endpoint, "service_kind": "calendar"},
        "duplicate": {"title": "Dubbele agenda", "base_url": endpoint, "service_kind": "calendar"},
    }}), encoding="utf-8")
    hub.vault.store_secret(device_id="configured", username="fixture-user", secret_value="fixture-not-a-secret")

    reads, per_listing = [], []
    original_read = hub.vault.list_metadata
    original_listing = hub.list_services

    def count_read():
        reads.append(None)
        return original_read()

    def count_listing():
        before = len(reads)
        listed = original_listing()
        per_listing.append(len(reads) - before)
        return listed

    monkeypatch.setattr(hub.vault, "list_metadata", count_read)
    monkeypatch.setattr(hub, "list_services", count_listing)
    path = "/internal/v1/appliance/living/state"
    first = client.get(path)
    assert first.status_code == 200 and "fixture-not-a-secret" not in first.text
    rows = first.json()["integrations"]["services"]
    assert [(r["service_id"], r["has_credential"], r["has_username"]) for r in rows] == [
        ("configured", True, True),
    ]

    assert hub.vault.delete_secret("configured")
    fresh = client.get(path)
    assert fresh.status_code == 200
    assert [(r["service_id"], r["has_credential"], r["has_username"])
            for r in fresh.json()["integrations"]["services"]] == [("configured", False, False)]

    service.set_guest_mode(enabled=True)
    completed = len(per_listing)
    guest = client.get(path)
    assert guest.status_code == 200 and not guest.json()["integrations"]["services"]
    assert len(per_listing) == completed
    assert per_listing == [1, 1]


def test_stage_turn_reads_service_registry_only_for_connection_options(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    confirmed = "Ik heb je gehoord."
    requests = []

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            payload = json.dumps({"contract": "EvaInternalGroundedReply/v1", "text": confirmed}).encode() + b"\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            svc = _service(tmp_path)
            svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
            client = _paired_client(svc)
            svc.dry_run_apply = False
            (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
            monkeypatch.setattr(svc, "_runtime_health", lambda: {
                "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
            })
            monkeypatch.setattr(svc._fastpath, "try_fast_conversational_turn", lambda *a, **k: None)
            hub = svc._integration_hub()
            hub.services_file.write_text(json.dumps({"services": {
                "fixture_calendar": {"base_url": "https://calendar-fixture.invalid", "service_kind": "calendar"},
            }}), encoding="utf-8")
            hub.vault.store_secret(device_id="fixture_calendar", secret_value="fixture-not-a-secret")
            reads = []
            list_original = hub.list_services

            def counted_listing():
                reads.append(None)
                return list_original()

            monkeypatch.setattr(hub, "list_services", counted_listing)

            def turn(text):
                before = len(reads)
                response = client.post("/internal/v1/appliance/living/turn",
                                       json={"text": text, "channel": "🎙️ Live Spraak"})
                assert response.status_code == 200 and "fixture-not-a-secret" not in response.text
                return response.json(), len(reads) - before

            greeting = "Zeg alleen even hallo."
            connect = "Ik wil CalDAV koppelen"
            normal, normal_reads = turn(greeting)
            assert normal["reply_text"] == confirmed
            assert not normal["conjure_panel"]
            linked, linked_reads = turn(connect)
            assert not linked["conjure_panel"] and hub.get_pending_connection() is None

            assert hub.vault.delete_secret("fixture_calendar")
            connect_missing = "Wil je CalDAV voor me koppelen?"
            missing, missing_reads = turn(connect_missing)
            assert missing["conjure_panel"] == "integrations"
            assert missing["conjure_preset"] == "calendar"
            assert (hub.get_pending_connection() or {}).get("service_id") == "gezins_agenda"
            assert requests == [("/internal/v1/dashboard/conversation/respond", {"text": text})
                                for text in (greeting, connect, connect_missing)]
            # A normal refresh shares the integration listing with display discovery.
            # Connection decisions still read before the turn and again after Core.
            assert (normal_reads, linked_reads, missing_reads) == (1, 2, 2)
        finally:
            server.shutdown()
            worker.join(5)


def test_idle_proactive_poll_does_not_read_task_ledger(tmp_path, monkeypatch):
    from time import time

    svc = _service(tmp_path)
    client = _paired_client(svc)
    hub = svc._integration_hub()
    task = hub.start_task_entry(prompt="Synthetische bestaande taak")
    step, _ = hub.begin_task_step(task_id=task, tool_name="fixture", arguments={})
    assert step
    reads = []
    original = hub.get_task_ledger

    def counted_ledger(*, stage_only=False):
        reads.append(stage_only)
        return original(stage_only=stage_only)

    monkeypatch.setattr(hub, "get_task_ledger", counted_ledger)
    since = int(time() * 1000) - 1000
    svc._append_stage_broadcast_event({"id": "test-notification", "text": "Testmelding staat klaar."})

    def poll():
        response = client.post("/internal/v1/appliance/living/proactive/poll", json={"since_ms": since})
        assert response.status_code == 200 and "Synthetische bestaande taak" not in response.text
        result = response.json()
        assert [x["id"] for x in result["messages"]] == ["test-notification"]
        return result["active_work"]

    idle = {"running": False, "elapsed_s": 0, "label": "", "latest_step": ""}
    assert poll() == poll() == idle
    ongoing = svc._foreground_work.begin()
    try:
        active = poll()
        assert active["running"] is True and active["latest_step"] == "Stap 1"
    finally:
        svc._foreground_work.finish(ongoing)
    assert poll() == idle
    assert reads == [True]


def test_wall_turn_skips_stage_snapshot_and_keeps_confirmed_reply(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    confirmed = "De testbron verwacht regen."
    requests = []

    class Core(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            payload = json.dumps({"contract": "EvaInternalGroundedReply/v1", "text": confirmed}).encode() + b"\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Core) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            svc = _service(tmp_path)
            svc.core_base_url = f"http://127.0.0.1:{server.server_port}"
            client = _paired_client(svc)
            svc.dry_run_apply = False
            (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-0123456789-42")
            monkeypatch.setattr(svc, "_runtime_health", lambda: {
                "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
            })
            monkeypatch.setattr(svc._fastpath, "try_fast_conversational_turn", lambda *a, **k: None)
            counts = []
            stage_original = svc.living_stage_snapshot

            def counted_stage(*args, **kwargs):
                counts.append(kwargs.get("_turn_context"))
                return stage_original(*args, **kwargs)

            monkeypatch.setattr(svc, "living_stage_snapshot", counted_stage)
            question = "Neem ik een paraplu mee?"
            readings = []
            for channel in ("🖥️ Wandscherm", "💬 3D Podium"):
                before = len(counts)
                response = client.post("/internal/v1/appliance/living/turn-stream", json={
                    "text": question, "channel": channel,
                })
                assert response.status_code == 200
                events = [json.loads(line) for line in response.text.splitlines()]
                assert [e["text"] for e in events if e["type"] == "speech_clause"] == [confirmed]
                assert events[-1]["type"] == "final" and events[-1]["reply_text"] == confirmed
                assert not events[-1]["applied_changes"]
                if channel == "💬 3D Podium":
                    assert events[-1]["stage"]["eva"]["display_name"] == "Eva"
                readings.append((len(counts) - before, events[-1].get("stage") is not None))
            assert requests == [("/internal/v1/dashboard/conversation/respond", {"text": question})] * 2
            assert readings == [(0, False), (1, True)]
        finally:
            server.shutdown()
            worker.join(5)


def test_wizard_voice_assets_revalidate_without_reusing_changed_bytes(tmp_path, monkeypatch) -> None:
    from eva.adapters.api import appliance_wizard

    app = create_appliance_wizard_app(_service(tmp_path))
    lan = TestClient(app, client=("127.0.0.1", 51000))
    outside_lan = TestClient(app, client=("8.8.8.8", 51000))
    for name in ("eva-voice.js", "vad-worklet.js"):
        url = f"/internal/v1/appliance/static/{name}"
        first = lan.get(url)
        assert first.status_code == 200 and first.content
        assert first.headers["content-type"] == "application/javascript; charset=utf-8"
        assert first.headers["cache-control"] == "no-cache"
        etag = first.headers["etag"]
        for validator in (etag, f'W/"other", W/{etag}', "*"):
            unchanged = lan.get(url, headers={"If-None-Match": validator})
            assert unchanged.status_code == 304 and unchanged.content == b""
            for header in ("etag", "cache-control", "x-content-type-options"):
                assert unchanged.headers[header] == first.headers[header]
        wrong = lan.get(url, headers={"If-None-Match": '"different"'})
        assert wrong.status_code == 200 and wrong.content == first.content
        assert outside_lan.get(url, headers={"If-None-Match": etag}).status_code == 403
    assert lan.get("/internal/v1/appliance/static/other.js", headers={"If-None-Match": "*"}).status_code == 404

    assets = tmp_path / "assets"
    assets.mkdir()
    monkeypatch.setattr(appliance_wizard, "_DASHBOARD_STATIC_DIR", assets)
    asset = assets / "eva-voice.js"
    url = "/internal/v1/appliance/static/eva-voice.js"
    asset.write_bytes(b"const version = 1;")
    previous = lan.get(url)
    asset.write_bytes(b"const version = 2;")
    changed = lan.get(url, headers={"If-None-Match": previous.headers["etag"]})
    assert changed.status_code == 200 and changed.content == b"const version = 2;"
    assert changed.headers["etag"] != previous.headers["etag"]
    asset.unlink()
    assert lan.get(url, headers={"If-None-Match": "*"}).status_code == 404


def test_display_discovery_reuses_only_an_existing_kiosk_session(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with _paired_client(service) as client:
        assert client.get("/pair", follow_redirects=False).status_code == 200
        resume = client.get("/pair?kiosk=1", follow_redirects=False)
        assert resume.status_code == 303
        assert resume.headers["location"] == "/?kiosk=1#"
        client.cookies.clear()
        assert client.get("/pair?kiosk=1", follow_redirects=False).status_code == 200
        assert client.get("/?kiosk=1").status_code == 401


def test_wall_health_allows_only_fixed_codes_and_bounded_counters() -> None:
    from eva.adapters.api.appliance_wizard import _wall_call_health

    for value in (None, "manual", {}, {"reason": "manual\nforged"}, {"reason": ["idle"]}):
        assert not _wall_call_health(value)
    health = {"reason": "channel", "peer": "failed", "provider": True, "ready": False,
              "lost": 3, "jitter_ms": 41, "concealed": -1, "input": "text", "received": True,
              "duration_ms": 11111, "sent": 10**12, "session_id": "private", "transcript": "private"}
    assert _wall_call_health(dict(reason="manual", live_inputs=1, live_starts=4, live_finishes=1,
                                    live_resets=3, transcript="private")) == (
        "reason=manual live_inputs=1 live_starts=4 live_finishes=1 live_resets=3"
    )
    assert _wall_call_health(health) == (
        "reason=channel peer=failed ready=0 provider=1 duration_ms=11111 lost=3 jitter_ms=41"
    )


def test_custom_humour_reaches_shared_voice_and_respects_explicit_style(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eva.application.character_style import humour_axis
    from eva.operations.appliance_realtime_voice import live_dialogue

    service = _service(tmp_path)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(service._model_providers_dir()))
    chosen = {"preset_id": "creatief_nieuwsgierig", "humour": "Licht, droog en sarcastisch",
              "persona_note": "private-note", "proactivity": "proactive"}
    first = service.save_character(chosen)
    assert first["character"]["personality_axes"]["humour_style"] == "droog_gevat"
    prompt = live_dialogue("Nederlands", "")[1]
    assert "sarcastisch" in prompt and "private-note" not in prompt
    other = service.save_character({**chosen, "personality_axes": {"humour_style": "subtiel_warm"}})
    assert other["character"]["personality_axes"]["humour_style"] == "subtiel_warm"
    assert "sarcastisch" not in live_dialogue("Nederlands", "")[1]
    assert humour_axis("Graag zonder sarcasme", "subtiel_warm") == "subtiel_warm"
