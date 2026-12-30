"""Unit & API tests for the customizable Family Wall Dashboard (`/wand`, #37)."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.wall_dashboard import (
    WALL_DASHBOARD_CONTRACT,
    WallDashboardStore,
    build_wall_dashboard_snapshot,
    normalize_wall_dashboard_config,
)


def test_wall_dashboard_normalization_and_mcp_customization(tmp_path: Path) -> None:
    store = WallDashboardStore(tmp_path / "wall-dashboard-config.json")
    initial = store.load()
    assert initial["contract"] == WALL_DASHBOARD_CONTRACT
    assert initial["theme"] == "midnight-glass"
    assert initial["layout"] == "agenda-focus"
    assert initial["wall_as_default_kiosk"] is True

    # Invalid values fall back cleanly
    sanitized = normalize_wall_dashboard_config(
        {
            "theme": "unknown-theme",
            "layout": "invalid",
            "screensaver_after_minutes": 999,
            "members": [{"name": "Ouder", "color": "not-a-color", "calendar_entity": "INVALID!!"}],
            "ha_pinned_entities": ["light.keuken", "BAD ENTITY"],
        }
    )
    assert sanitized["theme"] == "midnight-glass"
    assert sanitized["layout"] == "agenda-focus"
    assert sanitized["screensaver_after_minutes"] == 240
    assert sanitized["members"][0]["color"] == "#38BDF8"
    assert sanitized["members"][0]["calendar_entity"] == ""
    assert sanitized["ha_pinned_entities"] == ["light.keuken"]

    # Eva customizes theme, layout, widget visibility, member color, event & HA pin via MCP tool
    r1 = store.handle_mcp_tool(
        {
            "actie": "stel_stijl_in",
            "titel": "Ons Wandscherm",
            "thema": "skylight-light",
            "indeling": "burrow-grid",
            "agenda_weergave": "3day",
            "wandscherm_als_standaard": True,
        }
    )
    assert r1["ok"] is True
    assert r1["wandscherm"]["theme"] == "skylight-light"
    assert r1["wandscherm"]["layout"] == "burrow-grid"
    assert r1["wandscherm"]["calendar_view"] == "3day"
    assert r1["wandscherm"]["wall_as_default_kiosk"] is True
    assert r1["wandscherm"]["updated_by"] == "eva"

    r2 = store.handle_mcp_tool(
        {
            "actie": "beheer_widget",
            "widget": "tasks",
            "zichtbaar": False,
            "kolom": "left",
            "grootte": "large",
        }
    )
    assert r2["ok"] is True
    assert r2["widget"]["enabled"] is False
    assert r2["widget"]["column"] == "left"
    assert r2["widget"]["size"] == "large"

    r3 = store.handle_mcp_tool(
        {
            "actie": "beheer_gezinslid",
            "naam": "Gezinslid A",
            "kleur": "#EC4899",
            "agenda_entity": "calendar.gezin",
        }
    )
    assert r3["ok"] is True
    assert any(m["name"] == "Gezinslid A" and m["color"] == "#EC4899" for m in r3["wandscherm"]["members"])

    r4 = store.handle_mcp_tool(
        {
            "actie": "agenda_toevoegen",
            "titel": "Zwemles",
            "datum": "2026-12-03",
            "starttijd": "16:30",
            "eindtijd": "17:15",
            "naam": "Gezinslid A",
        }
    )
    assert r4["ok"] is True
    assert r4["afspraak"]["title"] == "Zwemles"

    r5 = store.handle_mcp_tool({"actie": "huis_knop_vastpinnen", "entity_id": "light.keuken"})
    assert r5["ok"] is True
    assert "light.keuken" in r5["wandscherm"]["ha_pinned_entities"]

    r6 = store.handle_mcp_tool({"actie": "agenda_verwijderen", "titel": "Zwemles"})
    assert r6["ok"] is True
    assert store.load()["custom_events"] == []


def test_wall_dashboard_snapshot_aggregates_local_board_and_home_assistant(tmp_path: Path) -> None:
    store = WallDashboardStore(tmp_path / "wall-dashboard-config.json")
    store.handle_mcp_tool(
        {
            "actie": "beheer_gezinslid",
            "naam": "Familie",
            "kleur": "#10B981",
            "agenda_entity": "calendar.familie",
        }
    )
    store.add_event(
        {
            "title": "Koken met z'n allen",
            "date": "2026-12-02",
            "start_time": "18:00",
            "member_id": "familie",
        }
    )

    def _fake_ha(method: str, path: str, _timeout: float) -> tuple[int, bytes]:
        assert method == "GET"
        if path == "/api/states":
            payload: list[dict[str, Any]] = [
                {
                    "entity_id": "weather.thuis",
                    "state": "partlycloudy",
                    "attributes": {"friendly_name": "Thuis", "temperature": 11, "humidity": 72},
                },
                {
                    "entity_id": "calendar.familie",
                    "state": "off",
                    "attributes": {"friendly_name": "Familieagenda"},
                },
                {
                    "entity_id": "person.bewoner",
                    "state": "home",
                    "attributes": {"friendly_name": "Bewoner"},
                },
                {
                    "entity_id": "timer.oven",
                    "state": "active",
                    "attributes": {"friendly_name": "Oven", "remaining": "0:12:00"},
                },
                {
                    "entity_id": "light.keuken",
                    "state": "on",
                    "attributes": {"friendly_name": "Keukenlamp"},
                },
            ]
            return 200, json.dumps(payload).encode("utf-8")
        if path.startswith("/api/calendars/calendar.familie"):
            cal_events = [
                {
                    "summary": "Tandarts",
                    "start": {"dateTime": "2026-12-02T10:30:00+01:00"},
                    "end": {"dateTime": "2026-12-02T11:00:00+01:00"},
                    "location": "Centrum",
                }
            ]
            return 200, json.dumps(cal_events).encode("utf-8")
        return 404, b""

    snap = build_wall_dashboard_snapshot(
        store=store,
        family_board={"groceries": [{"id": "g1", "label": "Melk", "done": False}], "focus_items": [], "pinned_note": {"text": "Fijne dag!"}},
        ha_requester=_fake_ha,
        installation_name="Eva Test",
        now_local=datetime(2026, 12, 1, 18, 0, 0),
    )
    assert snap["contract"] == "EvaWallDashboardSnapshot/v1"
    assert snap["weather"]["available"] is True
    assert snap["weather"]["temperature"] == 11
    assert snap["home_assistant"]["connected"] is True
    assert snap["home_assistant"]["controls"][0]["entity_id"] == "light.keuken"
    assert snap["home_assistant"]["timers"][0]["label"] == "Oven"
    assert snap["home_assistant"]["presence"][0]["state"] == "home"
    titles = [e["title"] for e in snap["events"]]
    assert titles == ["Tandarts", "Koken met z'n allen"]
    assert snap["events"][0]["color"] == "#10B981"


def test_wall_dashboard_api_routes_and_kiosk_default_toggle(tmp_path: Path) -> None:
    service = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )
    app = create_appliance_wizard_app(service)
    client = TestClient(
        app,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 51000),
    )

    # Pair via loopback
    pair_res = client.post("/internal/v1/appliance/pair-local", json={})
    assert pair_res.status_code == 204

    # /wand serves the Skylight/Burrow Wall Dashboard HTML
    wand_res = client.get("/wand")
    assert wand_res.status_code == 200
    assert "Eva · Gezins-Hoofdscherm" in wand_res.text
    assert "EvaDisplayNative" in wand_res.text

    # Snapshot + config update + event add/remove
    snap_res = client.get("/internal/v1/appliance/wall-dashboard/snapshot")
    assert snap_res.status_code == 200
    assert snap_res.json()["config"]["theme"] == "midnight-glass"

    # By default /?kiosk=1 opens the Wall Dashboard directly while /?kiosk=1&stage=1 keeps 3D Stage!
    kiosk_res = client.get("/?kiosk=1")
    assert kiosk_res.status_code == 200
    assert "Eva · Gezins-Hoofdscherm" in kiosk_res.text

    stage_res = client.get("/?kiosk=1&stage=1")
    assert stage_res.status_code == 200
    assert "Eva · Gezins-Hoofdscherm" not in stage_res.text
    assert 'href="/wand"' in stage_res.text

    # Toggling wall_as_default_kiosk=False returns /?kiosk=1 to 3D Stage
    cfg_off = client.post(
        "/internal/v1/appliance/wall-dashboard/config",
        json={"wall_as_default_kiosk": False},
    )
    assert cfg_off.status_code == 200
    kiosk_stage = client.get("/?kiosk=1")
    assert kiosk_stage.status_code == 200
    assert 'href="/wand"' in kiosk_stage.text

    # Turn back on for wall dashboard default
    cfg_res = client.post(
        "/internal/v1/appliance/wall-dashboard/config",
        json={"theme": "warm-linen", "wall_as_default_kiosk": True},
    )
    assert cfg_res.status_code == 200
    assert cfg_res.json()["config"]["theme"] == "warm-linen"

    ev_res = client.post(
        "/internal/v1/appliance/wall-dashboard/events",
        json={"action": "add", "title": "Ouderavond", "date": "2026-12-04", "start_time": "19:30"},
    )
    assert ev_res.status_code == 200
    assert ev_res.json()["ok"] is True

    # Also verify Eva's MCP gateway tool `beheer_wandscherm` uses the exact same file!
    hub = UniversalIntegrationHub(tmp_path / "runtime")
    mcp_res = hub.handle_wall_dashboard_tool({"actie": "overzicht"})
    assert mcp_res["ok"] is True
    assert mcp_res["wandscherm"]["theme"] == "warm-linen"
    assert len(mcp_res["wandscherm"]["custom_events"]) == 1


def test_wall_status_identifies_the_conversation_partner() -> None:
    assert "Verbinden met Eva" in WALL_DASHBOARD_HTML
    assert "Eva luistert" in WALL_DASHBOARD_HTML
    assert "ChatGPT Live luistert" not in WALL_DASHBOARD_HTML


def test_wall_dashboard_html_has_balanced_script_and_no_private_data() -> None:
    assert "<script>" in WALL_DASHBOARD_HTML and "</script>" in WALL_DASHBOARD_HTML
    assert "10.0.20." not in WALL_DASHBOARD_HTML
    assert "Lola" not in WALL_DASHBOARD_HTML


def test_fastpath_show_shopping_list_opens_family_tab_and_routes_client_id(tmp_path: Path) -> None:
    service = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )
    hub = service._integration_hub()
    hub.handle_family_board_tool(
        {"actie": "boodschap_toevoegen", "tekst": "Havermelk", "voor_wie": "Gezin", "detail": ""}
    )

    fast = service._fastpath
    for phrase in (
        "Laat mij ons boodschappenlijstje zien",
        "Toon het boodschappenlijstje",
        "Open het gezinsbord",
    ):
        hit = fast.try_fast_conversational_turn(phrase, owner_name="Bewoner")
        assert hit is not None, f"Expected fastpath hit for: {phrase}"
        assert hit["fastpath_kind"] == "family_board_grocery_read"
        assert hit["open_spatial_tab"] == "gezin"
        assert hit["stage_refresh"] is True
        assert "Havermelk" in hit["reply_text"]

    # Verify broadcast ring preserves open_spatial_tab + target_client_id and reports active voice client
    service._record_active_voice_client("kiosk_unifi21")
    ev = service._append_stage_broadcast_event(
        {
            "kind": "work_return",
            "title": "Boodschappen",
            "text": "Geopend",
            "open_spatial_tab": "gezin",
            "target_client_id": "kiosk_unifi21",
        }
    )
    assert ev["open_spatial_tab"] == "gezin"
    assert ev["target_client_id"] == "kiosk_unifi21"

    polled = service.poll_proactive_stage_messages({"since_ms": 1, "client_id": "web_laptop1"})
    assert polled["active_voice_client_id"] == "kiosk_unifi21"
    matched = [m for m in polled["messages"] if m.get("id") == ev["id"]]
    assert len(matched) == 1
    assert matched[0]["open_spatial_tab"] == "gezin"
    assert matched[0]["target_client_id"] == "kiosk_unifi21"

    # Voice navigation fastpaths ("laat wandscherm zien" & "laat 3D Eva zien", #47)
    for phrase in ("Laat het wandscherm zien", "Open het wandscherm", "Ga naar het dashboard"):
        nav_hit = fast.try_fast_conversational_turn(phrase, owner_name="Bewoner")
        assert nav_hit is not None, f"Expected wall navigation fastpath for: {phrase}"
        assert nav_hit["navigate_url"] == "/wand"

    back_hit = fast.try_fast_conversational_turn("Laat 3D Eva zien", owner_name="Bewoner")
    assert back_hit is not None
    assert back_hit["navigate_url"] == "/?kiosk=1&stage=1"

    nav_ev = service._append_stage_broadcast_event(
        {
            "kind": "voice_delegation",
            "title": "Wandscherm",
            "text": "Ik schakel naar het wandscherm",
            "navigate_url": "/wand",
            "target_client_id": "kiosk_unifi21",
        }
    )
    assert nav_ev["navigate_url"] == "/wand"
    assert nav_ev["target_client_id"] == "kiosk_unifi21"


def test_wall_reload_service_restart_and_stt_wake_fixes(tmp_path: Path) -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML

    service = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )
    app = create_appliance_wizard_app(service)
    client = TestClient(
        app,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 51001),
    )
    assert client.post("/internal/v1/appliance/pair-local", json={}).status_code == 204

    # Snapshot exposes server_boot_id for automatic kiosk refresh on update/restart
    snap = client.get("/internal/v1/appliance/wall-dashboard/snapshot").json()
    assert isinstance(snap.get("server_boot_id"), str) and len(snap["server_boot_id"]) >= 8

    # Safe service restart endpoint works in dry_run_apply
    res_ok = client.post("/internal/v1/appliance/services/restart", json={})
    assert res_ok.status_code == 200
    body_ok = res_ok.json()
    assert body_ok["ok"] is True
    assert "eva2-local-core.service" in body_ok["restarted_services"]

    # Active foreground work defers restart unless force=True
    active = service._foreground_work.begin()
    try:
        res_def = client.post("/internal/v1/appliance/services/restart", json={})
        assert res_def.status_code == 200
        body_def = res_def.json()
        assert body_def["deferred_active_work"] is True
        assert body_def["force_available"] is True

        res_force = client.post("/internal/v1/appliance/services/restart", json={"force": True})
        assert res_force.status_code == 200
        assert res_force.json().get("deferred_active_work") is not True
    finally:
        service._foreground_work.finish(active)

    # UI guards: wall reload button, service restart controls, direct ChatGPT Live WebRTC & dual-engine wake
    assert 'id="btn-wall-reload"' in WALL_DASHBOARD_HTML
    assert 'id="sys-restart-services-btn"' in WALL_DASHBOARD_HTML
    assert 'id="sys-update-btn"' in WALL_DASHBOARD_HTML
    assert "/internal/v1/appliance/living/realtime/webrtc" in WALL_DASHBOARD_HTML
    assert "startWallLiveCall" in WALL_DASHBOARD_HTML
    assert "WALL_LIVE_IDLE_MS" not in WALL_DASHBOARD_HTML
    assert "sampleRate: 16000" in WALL_DASHBOARD_HTML
    assert "startWallWebSpeechEngine" in WALL_DASHBOARD_HTML
    assert "server_boot_id" in WALL_DASHBOARD_HTML
    assert 'id="btn-hud-reload-page"' in IMMERSIVE_STAGE_HTML
    assert 'id="btn-hud-restart-services"' in IMMERSIVE_STAGE_HTML

    # One-breath "Hey Eva, doe dit of dat" without unsolicited greetings
    assert "zeg het eens!" not in IMMERSIVE_STAGE_HTML
    assert "ik luister live met je mee" not in IMMERSIVE_STAGE_HTML
    assert "Hoi Eva! Begroet" not in IMMERSIVE_STAGE_HTML
    for dashboard in (IMMERSIVE_STAGE_HTML, WALL_DASHBOARD_HTML):
        assert 'src="/internal/v1/appliance/static/eva-voice.js"' in dashboard
        assert "window.createEvaWakeSentinel({" in dashboard
    ev_js = client.get("/internal/v1/appliance/static/eva-voice.js")
    assert ev_js.status_code == 200 and "MAX_UTTERANCE_SAMPLES = 80000" in ev_js.text
    vw_js = client.get("/internal/v1/appliance/static/vad-worklet.js")
    assert vw_js.status_code == 200 and "eva-vad-worklet" in vw_js.text
    assert "pendingWakeTimer" in IMMERSIVE_STAGE_HTML
    assert "pendingWakeTimer" in WALL_DASHBOARD_HTML
    assert "AUTO_SLEEP_IDLE_MS" not in IMMERSIVE_STAGE_HTML

    # Regression guard: Android WebView stub SpeechRecognition must NEVER disable offline Vosk /wake-check!
    assert "sr.onstart = () => { wallWebSpeechHealthy = true; }" not in WALL_DASHBOARD_HTML
    assert "sr.onstart = () => { stateObj.webSpeechHealthy = true; }" not in IMMERSIVE_STAGE_HTML
    assert "isAndroidWebView" in WALL_DASHBOARD_HTML
    assert "isAndroidWebView" in IMMERSIVE_STAGE_HTML
    assert "ev.type === 'speech_clause'" in WALL_DASHBOARD_HTML
    assert "enqueueClauseSpeech" in WALL_DASHBOARD_HTML
    assert 60.0 <= service._wake_daemon.IDLE_REAP_SECONDS <= 180.0
    assert "createDynamicsCompressor" not in WALL_DASHBOARD_HTML
    assert "createDynamicsCompressor" not in IMMERSIVE_STAGE_HTML
    assert "sess.sttBusy" in IMMERSIVE_STAGE_HTML
    assert 'id="stage-live-overlay"' in WALL_DASHBOARD_HTML
    assert 'id="wall-live-overlay"' in IMMERSIVE_STAGE_HTML
    assert "faster-whisper" in str(service._wake_daemon.status().get("engine") or "") or "vosk" in str(
        service._wake_daemon.status().get("engine") or ""
    )

    # Dutch Vosk phonetic wake-phrase matching ("hij eva", "hee eva", "hey eva") + anti-'even' guard
    from eva.adapters.local_tokenizer import native_text

    for ok_phrase in ("hey eva", "hé eva", "hij eva doe het licht aan", "hee eva", "ey eva", "hoi eva", "oké eva"):
        assert native_text().legacy_wake({"grammar_text": ok_phrase, "eva_conf": 1.0}, "vosk")["detected"], f"Expected wake match for: {ok_phrase}"
    assert not native_text().legacy_wake({"full_text": "wacht even ik kom zo"}, "vosk")["detected"]

    # Natural Dutch Home Assistant light fastpath matches real spoken phrasings (<200ms, no 8s Core trip!)
    from eva.operations.appliance_fastpath import ApplianceFastPathEngine

    cases = [
        ("Nou, ik wil dat je de licht in de douche uitzet", "lampen_uit", "douche"),
        ("maar weer aan in de douche", "lampen_aan", "douche"),
        ("Kun je op de gang boven aandoen?", "lampen_aan", "gang boven"),
        ("Doe de keukenlamp uit", "lampen_uit", "keuken"),
        ("Dim de woonkamer naar 40%", "dim_lampen", "woonkamer"),
    ]
    for phrase, exp_act, exp_target in cases:
        parsed = ApplianceFastPathEngine._parse_natural_light_command(phrase.lower())
        assert parsed is not None, f"Missed fastpath for: {phrase}"
        assert parsed[0] == exp_act, f"Wrong action for {phrase}: {parsed}"
        assert exp_target in parsed[1], f"Wrong target for {phrase}: {parsed}"

    for non_cmd in (
        "Waarom duurde het zo lang voordat jij een opdracht uitvoert?",
        "Staat het licht in de douche aan?",
        "Welke lampen staan er aan?",
        "Nou, het wakeword lijkt niet te werken.",
    ):
        assert ApplianceFastPathEngine._parse_natural_light_command(non_cmd.lower()) is None


def test_slice1_unified_eva_dashboard_aliases_voice_context_and_cross_channel_photo(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import UTC
    from types import SimpleNamespace
    from eva.application.conversation import ConversationActionCall, ConversationTurn
    from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
    from eva.operations.appliance_realtime_voice import _LoopbackEvaVoiceBridge
    from eva.operations.mcp_plugins.catalog import TOOL_GUIDES_NL

    # 1. `beheer_wandscherm` guide matches real themes/widgets & accepts Dutch/English aliases
    assert "warm-linen" in TOOL_GUIDES_NL["beheer_wandscherm"]
    assert "groceries" in TOOL_GUIDES_NL["beheer_wandscherm"]

    store = WallDashboardStore(tmp_path / "wall")
    res_style = store.handle_mcp_tool({"actie": "stel_stijl_in", "thema": "warm_hout", "indeling": "twee_kolommen"})
    assert res_style["ok"] is True
    assert res_style["wandscherm"]["theme"] == "warm-linen"
    assert res_style["wandscherm"]["layout"] == "burrow-grid"

    res_widget = store.handle_mcp_tool({"actie": "beheer_widget", "widget": "boodschappen", "zichtbaar": True})
    assert res_widget["ok"] is True

    # 2. `build_wall_dashboard_snapshot` captures active HA `media_player.*` tracks with 0 extra HTTP calls
    def _ha_with_music(method: str, path: str, timeout_s: float) -> tuple[int, bytes]:
        if path == "/api/states":
            return 200, json.dumps(
                [
                    {
                        "entity_id": "media_player.woonkamer_sonos",
                        "state": "playing",
                        "attributes": {
                            "friendly_name": "Woonkamer Sonos",
                            "media_title": "Bohemian Rhapsody",
                            "media_artist": "Queen",
                            "media_album_name": "A Night at the Opera",
                        },
                    }
                ]
            ).encode("utf-8")
        return 404, b""

    snap = build_wall_dashboard_snapshot(
        store=store,
        family_board={},
        ha_requester=_ha_with_music,
        installation_name="Eva Test",
        now_local=datetime(2026, 12, 7, 9, 0, 0),
    )
    mps = snap["home_assistant"]["media_players"]
    assert len(mps) == 1
    assert mps[0]["artist"] == "Queen" and mps[0]["title"] == "Bohemian Rhapsody"

    # 3. Voice delegation preserves preceding live spoken turns for "zet dit op mijn Telegram"
    delegated_text = _LoopbackEvaVoiceBridge._extract_delegation_text(
        {
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "Wat is het weer vandaag?"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Het is 9 graden met af en toe zon."}]},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<realtime_delegation><input>Zet dat weerbericht even op mijn Telegram</input></realtime_delegation>",
                        }
                    ],
                },
            ]
        }
    )
    assert "Zet dat weerbericht even op mijn Telegram" in delegated_text
    assert "Het is 9 graden met af en toe zon." in delegated_text

    # 4. `/wand` or Stage turn (`dashboard:...`) delivers camera photo straight to verified Telegram!
    tok_file = tmp_path / "tg.tok"
    tok_file.write_text("123456:ABCDEF_valid_looking_bot_token_1234567890", encoding="utf-8")
    tok_file.chmod(0o600)
    bind_file = tmp_path / "bindings.json"
    bind_file.write_text(
        json.dumps(
            {
                "contract": "EvaTelegramPrincipalBindings/v2",
                "bindings": [
                    {
                        "telegram_user_id": 555001,
                        "principal_id": "11111111-1111-4111-8111-111111111111",
                        "principal_binding_id": "22222222-2222-4222-8222-222222222222",
                        "allowed_chat_ids": ["555001"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bind_file.chmod(0o600)
    monkeypatch.setenv("EVA_TELEGRAM_BOT_TOKEN_FILE", str(tok_file))
    monkeypatch.setenv("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE", str(bind_file))

    sent_photos: list[tuple[str, str, int]] = []

    def _fake_send_photo(self, chat_id: str, *, filename: str, raw_bytes: bytes, caption=None, reply_to_message_id=None) -> str:
        sent_photos.append((chat_id, filename, len(raw_bytes)))
        return f"telegram:{chat_id}:88"

    monkeypatch.setattr("eva.adapters.connectors.telegram.TelegramBotApiAdapter.send_photo_bytes", _fake_send_photo)

    now_utc = datetime.now(UTC).replace(microsecond=0)
    buf = CameraSnapshotRingBuffer(directory=tmp_path / "cam_buf")
    buf.record_snapshot(
        CameraSnapshot(
            entity_id="camera.voordeur",
            content_type="image/jpeg",
            data=b"\xff\xd8\xff\xe0testjpeg",
            retrieved_at=now_utc,
        ),
        area_id="voordeur",
        camera_label="Voordeur",
        scene_description="Er staat een pakketje bij de deur.",
    )
    rt = SimpleNamespace(
        _dashboard_owner_principal_id="11111111-1111-4111-8111-111111111111",
        _delegated_work_owner_service=None,
    )
    cam_actions = CameraPhotoConversationActions(lambda: rt, buffer_factory=lambda: buf)
    wand_turn = ConversationTurn.private(
        tenant_id="tenant:test",
        installation_id="install:test",
        principal_id="11111111-1111-4111-8111-111111111111",
        conversation_id="dashboard:22222222-2222-4222-8222-222222222222",
        message_id="dashboard:999",
        text="Stuur de foto van de voordeur naar mijn Telegram",
        occurred_at=now_utc.isoformat().replace("+00:00", "Z"),
    )
    receipt = cam_actions.execute(
        wand_turn,
        ConversationActionCall(
            "cam-wand",
            "send_camera_photo",
            {"operation": "send_photo", "source_mode": "recent_event", "area_or_hint": "voordeur"},
        ),
    )
    assert receipt.output["status"] == "telegram_photo_queued"
    assert receipt.output["telegram_photo_receipt"] == "telegram:555001:88"
    snap_out = receipt.output["snapshot"]
    assert isinstance(snap_out, dict)
    assert sent_photos == [("555001", f"{snap_out['snapshot_id']}.jpg", 12)]


def test_wall_snapshot_loads_each_board_config_once(tmp_path, monkeypatch):
    from collections import Counter

    from eva.operations.wall_dashboard_boards import WallBoardsRegistry
    from tests.api.test_appliance_wizard import _paired_client, _service

    svc = _service(tmp_path)
    client = _paired_client(svc)
    registry = WallBoardsRegistry(svc._model_providers_dir())
    _, main_store = registry.store_for_slug("gezin")
    main_store.update_config({"title": "Gezinsbord test", "theme": "warm-linen"})
    registry.create_or_update_board(slug_or_title="testkamer", title="Kamerbord test", theme="forest-burrow")
    assert registry.select_board("gezin")["ok"]

    loads = []
    load_original = WallDashboardStore.load

    def counted_load(store):
        loads.append(store.config_path.name)
        return load_original(store)

    monkeypatch.setattr(WallDashboardStore, "load", counted_load)
    path = "/internal/v1/appliance/wall-dashboard/snapshot"
    expected_reads = []

    def get_snapshot(board=""):
        loads.clear()
        resp = client.get(path, params={"bord": board} if board else {})
        assert resp.status_code == 200
        expected_reads.append(Counter(loads))
        return resp.json()

    main = get_snapshot()
    assert main["active_board"] == "gezin"
    assert main["config"]["title"] == "Gezinsbord test"
    assert next(b for b in main["boards"] if b["slug"] == "gezin")["theme"] == "warm-linen"
    room = get_snapshot("testkamer")
    assert room["active_board"] == "testkamer"
    assert room["config"]["title"] == "Kamerbord test"
    assert next(b for b in room["boards"] if b["slug"] == "gezin")["title"] == "Gezinsbord test"

    main_store.update_config({"title": "Gezinsbord nieuw"})
    fresh = get_snapshot()
    assert fresh["config"]["title"] == "Gezinsbord nieuw"
    assert next(b for b in fresh["boards"] if b["slug"] == "gezin")["title"] == "Gezinsbord nieuw"
    assert expected_reads == [
        Counter({"wall-dashboard-config.json": 1}),
        Counter({"wall-dashboard-config.json": 1, "testkamer.json": 1}),
        Counter({"wall-dashboard-config.json": 1}),
    ]


def test_wall_snapshot_formats_only_selected_controls_and_supported_domains(tmp_path: Path, monkeypatch) -> None:
    from eva.operations import wall_dashboard as wall

    label_names: list[str] = []

    class TrackedState(dict[str, Any]):
        def get(self, key: str, default: Any = None) -> Any:
            if key == "friendly_name":
                label_names.append(self[key])
            return super().get(key, default)

    def state(entity: str, status: str = "on") -> dict[str, Any]:
        return {"entity_id": entity, "state": status, "attributes": {"friendly_name": entity}}

    rows = [state(f"sensor.ignored_{i}") for i in range(600)]
    rows += [state("light.offline", "unavailable"), *(state(f"light.item_{i}") for i in range(20)),
             state("switch.pinned", "off"), state("scene.pinned"), state("person.fixture", "home")]
    raw = json.dumps(rows).encode()

    def request(method: str, path: str, _timeout: float) -> tuple[int, bytes]:
        assert (method, path) == ("GET", "/api/states")
        return 200, raw

    monkeypatch.setattr(wall, "_wall_states", lambda value: json.loads(value, object_hook=TrackedState))
    store = WallDashboardStore(tmp_path / "wall.json")
    config = wall.default_wall_dashboard_config()

    for pins, expected in (
        (["light.offline"], [f"light.item_{i}" for i in range(8)]),
        (["scene.pinned", "switch.pinned"], ["switch.pinned", "scene.pinned"]),
    ):
        label_names.clear()
        config["ha_pinned_entities"] = pins
        snapshot = build_wall_dashboard_snapshot(store=store, family_board={}, ha_requester=request, loaded_config=config)
        controls = snapshot["home_assistant"]["controls"]
        assert [control["entity_id"] for control in controls] == expected
        assert [control["label"] for control in controls] == expected
        assert [control["pinned"] for control in controls] == [entity in pins for entity in expected]
        assert snapshot["home_assistant"]["presence"] == [
            {"entity_id": "person.fixture", "name": "person.fixture", "state": "home"}
        ]
        assert sorted(label_names) == sorted(["person.fixture", *expected])


def test_wall_states_preserves_unicode_without_decoding_the_whole_inventory():
    from eva.operations import wall_dashboard as wall

    class Inventory(bytes):
        def decode(self, *args, **kwargs):
            raise AssertionError("A full Unicode copy would keep large buffers in the wall process")

    rows: list[dict[str, Any]] = [{"entity_id": f"light.test_{i}", "state": "on", "attributes": {"label": "x" * 640}}
            for i in range(2200)]
    rows[-1]["attributes"]["label"] = "Licht 💡 – één"
    raw = Inventory(json.dumps(rows, ensure_ascii=False).encode())
    assert wall._wall_states(raw) == rows


def test_wall_states_preserves_invalid_label_handling():
    from eva.operations.wall_dashboard import _wall_states

    assert _wall_states(b'[{"label":"A\xffB"}]') == [{"label": "A\ufffdB"}]
    with pytest.raises(ValueError):
        _wall_states(b'[{"label":"broken"}')


def test_wall_native_projection_preserves_public_fields_and_validates_art() -> None:
    from eva.application.task_runtime import engine
    from eva.operations.wall_dashboard_boards import validated_ha_media_picture_path

    native = engine()
    assert native.WALL_PROJECTION_VERSION == 1
    rows = [
        {"entity_id": "weather.offline", "state": "unknown"},
        {"entity_id": "weather.test", "state": "rainy", "attributes": {"temperature": 0, "humidity": 83}},
        {"entity_id": "weather.later", "state": "sunny"},
        {"entity_id": "calendar.home", "attributes": {"friendly_name": "Gezin"}},
        {"entity_id": "light.fixture", "state": "off"},
        {"entity_id": "switch.fixture", "state": "on"},
        {"entity_id": "timer.idle", "state": "idle"},
        {"entity_id": "timer.test", "state": "paused", "attributes": {"remaining": "00:00:12"}},
        {"entity_id": "person.fixture", "state": "home", "attributes": {"latitude": 51}},
        {"entity_id": "media_player.test", "state": "playing",
         "attributes": {"media_title": "🎧" * 100, "media_artist": "é" * 85,
                        "entity_picture": "/api/media_player_proxy/media_player.test?token=private"}},
        {"entity_id": "media_player.other", "state": "paused",
         "attributes": {"media_title": "Fixture", "entity_picture": "https://other.invalid/private"}},
    ]
    result = native.wall_entities(rows, {"switch.fixture"}, validated_ha_media_picture_path)
    weather, calendars, controls, timers, media, presence = result
    assert weather == {"entity_id": "weather.test", "label": "weather.test", "available": True,
                       "condition": "rainy", "temperature": 0, "temperature_unit": "°C", "humidity": 83}
    assert calendars == [{"entity_id": "calendar.home", "label": "Gezin"}]
    assert [row["entity_id"] for row in controls] == ["switch.fixture"]
    assert timers == [{"entity_id": "timer.test", "label": "timer.test", "state": "paused",
                       "remaining": "00:00:12", "finishes_at": ""}]
    assert presence == [{"entity_id": "person.fixture", "name": "person.fixture", "state": "home"}]
    assert media[0]["title"] == "🎧" * 96 and media[0]["artist"] == "é" * 80
    assert media[0]["art_url"].endswith("?entity_id=media_player.test")
    assert media[1]["art_url"] == "" and "private" not in repr(result)


def test_wall_releases_inventory_before_waiting_for_calendars(tmp_path: Path, monkeypatch) -> None:
    import weakref

    from eva.operations import wall_dashboard as wall

    class Inventory(list):
        pass

    references = []
    released = []

    def decode(_raw):
        rows = Inventory([{"entity_id": "calendar.home", "state": "on"}])
        references.append(weakref.ref(rows))
        return rows

    def request(method, path, timeout):
        if path == "/api/states":
            return 200, b"[]"
        released.append(references[0]() is None)
        return 200, b"[]"

    monkeypatch.setattr(wall, "_wall_states", decode)
    build_wall_dashboard_snapshot(store=WallDashboardStore(tmp_path / "wall.json"),
                                  family_board={}, ha_requester=request, family_calendar_entity="calendar.home")
    assert released == [True]


def test_malformed_device_text_does_not_hide_unrelated_cards() -> None:
    from eva.application.task_runtime import engine

    rows = [
        {"entity_id": "light.fixture", "state": "on"},
        {"entity_id": "timer.clock", "state": "bad\ud800"},
        {"entity_id": "light.\udfff", "state": "on"},
        {"entity_id": "weather.fixture", "state": "cloudy"},
    ]
    weather, _, controls, timers, _, _ = engine().wall_entities(rows, set(), lambda *_: None)
    assert [row["entity_id"] for row in controls] == ["light.fixture"]
    assert weather["entity_id"] == "weather.fixture" and timers == []
