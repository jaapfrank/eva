"""Comprehensive tests for #192 (per-person routes, weather & briefings) and #193 (music groove, multi-board `/wand` & AIDE²)."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML
from eva.adapters.connectors.home_assistant_family_calendar import (
    read_calendar_events_with_location,
    read_family_calendar,
)
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.personal_briefing_daemon import PersonalBriefingService
from eva.operations.personal_calendar_routes import TravelRouteProvider, _default_public_https_json, parse_ics_events
from eva.operations.wall_dashboard_boards import (
    WallBoardsRegistry,
    make_live_data_token,
    validated_ha_media_picture_path,
)


def _setup_service(tmp_path: Path) -> ApplianceSetupService:
    return ApplianceSetupService(
        workspace=tmp_path / "wizard",
        repo_root=Path(__file__).resolve().parents[3],
        runtime_root=tmp_path / "runtime",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )


def test_ics_parser_expands_rrule_tzid_exdate_recurrence_override_and_location() -> None:
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:standup-weekly@eva\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20261207T080000\r\n"
        "DTEND;TZID=Europe/Amsterdam:20261207T084500\r\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=4\r\n"
        "EXDATE;TZID=Europe/Amsterdam:20261209T080000\r\n"
        "SUMMARY:Project Overleg\r\n"
        "LOCATION:Stationsplein 1\\,\r\n  Utrecht\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:standup-weekly@eva\r\n"
        "RECURRENCE-ID;TZID=Europe/Amsterdam:20261211T080000\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20261211T093000\r\n"
        "DTEND;TZID=Europe/Amsterdam:20261211T101500\r\n"
        "SUMMARY:Verplaatst Overleg\r\n"
        "LOCATION:Zuidas, Amsterdam\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    now = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
    events = parse_ics_events(ics, now=now, days=10)
    # Monday Dec 7 (08:00), Wednesday Dec 9 skipped via EXDATE, Friday Dec 11 overridden to 09:30, Monday Dec 14 (08:00)
    assert [e["date"] for e in events] == ["2026-12-07", "2026-12-11", "2026-12-14"]
    assert events[0]["location"] == "Stationsplein 1, Utrecht"
    assert events[0]["start_time"] == "08:00"
    assert events[1]["summary"] == "Verplaatst Overleg"
    assert events[1]["start_time"] == "09:30"
    assert events[1]["location"] == "Zuidas, Amsterdam"


def test_ha_calendar_backward_compatible_and_location_opt_in() -> None:
    def _fake_ha(_method: str, _path: str, _timeout: float) -> tuple[int, bytes]:
        return 200, json.dumps(
            [
                {
                    "summary": "Tandarts",
                    "location": "Kerkstraat 12, Zwolle",
                    "start": {"dateTime": "2026-12-07T08:30:00+01:00"},
                    "end": {"dateTime": "2026-12-07T09:00:00+01:00"},
                }
            ]
        ).encode("utf-8")

    from zoneinfo import ZoneInfo

    now_nl = datetime(2026, 12, 7, 7, 0, tzinfo=ZoneInfo("Europe/Amsterdam"))
    legacy = read_family_calendar(_fake_ha, entity_id="calendar.gezin", now=now_nl, limit=1)
    assert legacy["ok"] is True
    assert "location" not in legacy["events"][0]

    with_loc = read_calendar_events_with_location(_fake_ha, entity_id="calendar.gezin", now=now_nl, limit=10)
    assert with_loc["ok"] is True
    assert with_loc["events"][0]["location"] == "Kerkstraat 12, Zwolle"


def test_travel_route_provider_per_person_isolation_and_early_pre_departure_before_0730(tmp_path: Path) -> None:
    rt_root = tmp_path / "runtime"
    mp_dir = rt_root / "work" / "model-providers"
    hh = HouseholdHeadSettings(mp_dir, owner_telegram_id=10001)
    hh.set_home_location(target="owner-jaap", home_location="Zwolle")
    hh.update_member_or_invite(
        action="upsert_member",
        display_name="Tante Noord",
        role="familie_extern",
        telegram_user_id=10003,
        home_location="Groningen",
    )

    # SSRF guard blocks unapproved hosts
    with pytest.raises(PermissionError):
        _default_public_https_json("https://127.0.0.1:8123/api/states")

    def _mock_public_api(url: str) -> Any:
        if "nominatim.openstreetmap.org" in url:
            if "Groningen" in url:
                return [{"lat": "53.2194", "lon": "6.5665", "name": "Groningen"}]
            if "Utrecht" in url:
                return [{"lat": "52.0907", "lon": "5.1214", "name": "Utrecht"}]
            return [{"lat": "52.5168", "lon": "6.0830", "name": "Zwolle"}]
        if "router.project-osrm.org" in url:
            return {
                "routes": [
                    {
                        "duration": 2700.0,  # 45 min
                        "distance": 88400.0,
                        "legs": [{"steps": [{"ref": "A28", "distance": 72000.0}]}],
                    }
                ]
            }
        if "api.open-meteo.com" in url:
            temp = 6.5 if "53.2194" in url else 8.2
            return {
                "current": {"temperature_2m": temp, "weather_code": 2},
                "daily": {"temperature_2m_max": [temp + 2.0], "precipitation_probability_max": [25]},
            }
        return {}

    hub = UniversalIntegrationHub(rt_root)
    # Add an early 07:30 appointment in Utrecht on the household wall calendar for owner
    hub.wall_dashboard.add_event(
        {
            "title": "Vroege Klantafspraak",
            "date": "2026-12-07",
            "start_time": "07:30",
            "end_time": "08:30",
            "member_id": "gezin",
            "note": "Stationsplein, Utrecht",
        }
    )

    sent_tg: list[tuple[str, str]] = []
    routes = TravelRouteProvider(mp_dir, http_get_json=_mock_public_api)
    svc = PersonalBriefingService(
        rt_root,
        hub=hub,
        route_provider=routes,
        telegram_sender=lambda chat_id, text: (sent_tg.append((chat_id, text)) or True),
        ha_states_fetcher=lambda: [],
    )

    # 1. Remote family member (`familie_extern`) gets Groningen weather & CANNOT see household `/wand` events!
    ext_members = [m for m in hh.status()["members"] if m["role"] == "familie_extern"]
    ext_mid = ext_members[0]["member_id"]
    ext_brief = svc.build_and_deliver_briefing(
        kind="weekoverzicht",
        target_person=ext_mid,
        caller_member_id=ext_mid,
        caller_role="familie_extern",
        deliver_telegram=True,
        now=datetime(2026, 12, 7, 7, 0, tzinfo=UTC),
    )
    assert ext_brief["ok"] is True
    assert "Groningen" in ext_brief["text_nl"]
    assert "6.5°C" in ext_brief["text_nl"]
    assert "Vroege Klantafspraak" not in ext_brief["text_nl"]

    # Cross-person privacy guard: `familie_extern` cannot query `owner-jaap`
    with pytest.raises(PermissionError):
        svc.build_and_deliver_briefing(
            kind="dagoverzicht",
            target_person="owner-jaap",
            caller_member_id=ext_mid,
            caller_role="familie_extern",
            deliver_telegram=False,
        )

    # 2. Early pre-departure alert fires BEFORE 07:30!
    # Appointment at 07:30 CET (06:30 UTC), 45 min drive + 15 min buffer => depart 06:30 CET (05:30 UTC)
    sent_tg.clear()
    due_1 = svc.run_due_checks(now=datetime(2026, 12, 7, 5, 31, tzinfo=UTC))
    assert len(due_1) == 1
    assert due_1[0]["kind"] == "departure_route"
    assert any(chat == "10001" and "A28" in txt and "Vroege Klantafspraak" in txt for chat, txt in sent_tg)

    # Idempotency: running 1 minute later sends 0 duplicate messages
    sent_tg.clear()
    due_2 = svc.run_due_checks(now=datetime(2026, 12, 7, 5, 32, tzinfo=UTC))
    assert due_2 == []
    assert sent_tg == []


def test_music_groove_ssrf_art_proxy_multi_board_dashboards_and_worker_safe_aide2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _setup_service(tmp_path)
    app = create_appliance_wizard_app(service)
    client = TestClient(
        app,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 53100),
    )
    assert client.post("/internal/v1/appliance/pair-local", json={}).status_code == 204

    # 1. SSRF-safe media_player_proxy validator blocks external origins & `//host`
    assert (
        validated_ha_media_picture_path(
            "/api/media_player_proxy/media_player.woonkamer?token=abc",
            "http://127.0.0.1:8123",
        )
        == "/api/media_player_proxy/media_player.woonkamer?token=abc"
    )
    assert validated_ha_media_picture_path("//evil.example/api/media_player_proxy/x", "http://127.0.0.1:8123") is None
    assert validated_ha_media_picture_path("http://evil.example:8123/api/media_player_proxy/x", "http://127.0.0.1:8123") is None
    assert validated_ha_media_picture_path("/api/hassio/addons", "http://127.0.0.1:8123") is None

    # 2. UI markers for `Nu speelt` + 3D Stage `grooveBeat`, eyelids & forearms
    assert "renderMusicWidget" in WALL_DASHBOARD_HTML
    assert "eq-bars" in WALL_DASHBOARD_HTML
    assert "grooveBeat" in IMMERSIVE_STAGE_HTML
    assert "LeftForeArm" in IMMERSIVE_STAGE_HTML
    assert "blinkVal" in IMMERSIVE_STAGE_HTML

    # 3. Fastpath does NOT hijack "Maak een nieuw dashboard"
    fp = service._fastpath.try_fast_conversational_turn("Maak een nieuw dashboard voor ons energieverbruik")
    assert fp is None
    fp_open = service._fastpath.try_fast_conversational_turn("Laat het wandscherm zien")
    assert fp_open is not None and fp_open["navigate_url"] == "/wand"

    # 4. Multi-board `/wand?bord=<slug>` creation, switching & readonly live-data HMAC token without cookies
    hub = UniversalIntegrationHub(service.runtime_root)
    b_res = hub.handle_wall_dashboard_tool(
        {
            "actie": "maak_nieuw_bord",
            "naam": "muziek",
            "titel": "Muziek & Sfeer",
            "thema": "bos_groen",
            "indeling": "twee_kolommen",
            "widget": "muziek,weer,huis",
            "zichtbaar": "",
            "kolom": "",
            "grootte": "",
            "kleur": "",
            "datum": "",
            "starttijd": "",
            "eindtijd": "",
            "entity_id": "",
            "verwijder": "",
            "agenda_weergave": "",
        }
    )
    assert b_res["ok"] is True
    assert b_res["navigate_url"] == "/wand?bord=muziek"
    assert b_res["wandscherm"]["theme"] == "forest-burrow"

    snap_music = client.get("/internal/v1/appliance/wall-dashboard/snapshot?bord=muziek")
    assert snap_music.status_code == 200
    assert snap_music.json()["active_board"] == "muziek"
    assert any(b["slug"] == "muziek" for b in snap_music.json()["boards"])

    # Readonly live feed works with HMAC token even from an uncookie'd sandboxed iframe
    unpaired = TestClient(app, headers={"host": "127.0.0.1:8765"}, client=("127.0.0.1", 53101))
    assert unpaired.get("/internal/v1/appliance/wall-dashboard/live-data").status_code == 401
    tok = make_live_data_token(service.runtime_root / "work" / "model-providers")
    live_ok = unpaired.get(f"/internal/v1/appliance/wall-dashboard/live-data?token={tok}")
    assert live_ok.status_code == 200
    assert live_ok.json()["contract"] == "EvaWallLiveFeed/v1"

    # 5. `AIDE²`: worker-sealed source files are protected from live runtime drift, while iterative skill evolution works
    blocked = hub.handle_aide2_tool(
        {
            "actie": "zelf_update_broncode",
            "doel_pad_of_id": "adapters/model/pydantic_conversation.py",
            "hypothese_of_doel": "Test worker seal guard",
            "nieuwe_code_of_json": "# should never overwrite sealed file\n",
            "test_cases_of_pytest": "",
            "pas_direct_toe": True,
        }
    )
    assert blocked["ok"] is False
    assert blocked["status"] == "worker_seal_protected"

    # Multi-candidate `draft -> sandbox test -> score -> promote` picks passing candidate & blocks tie/loss overwrite
    candidates_json = json.dumps(
        [
            {
                "hypothesis": "kapotte draft",
                "python_code": "def run_capability(ctx, params):\n    raise ValueError('boom')\n",
            },
            {
                "hypothesis": "werkende skill v1",
                "python_code": "def run_capability(ctx, params):\n    return {'sum': int(params.get('a', 0)) + int(params.get('b', 0))}\n",
            },
        ]
    )
    evo1 = hub.handle_aide2_tool(
        {
            "actie": "evolueer_vaardigheid",
            "doel_pad_of_id": "optel_test_skill",
            "hypothese_of_doel": "Tel twee getallen op",
            "nieuwe_code_of_json": candidates_json,
            "test_cases_of_pytest": json.dumps([{"a": 2, "b": 3, "_expect_keys": ["sum"]}]),
            "pas_direct_toe": True,
        }
    )
    assert evo1["ok"] is True
    assert evo1["promoted"] is True
    assert len(evo1["attempts"]) == 2
    assert evo1["sample_outputs"][0]["sum"] == 5

    # Failing regression candidate is NOT promoted over working reference
    evo_bad = hub.handle_aide2_tool(
        {
            "actie": "evolueer_vaardigheid",
            "doel_pad_of_id": "optel_test_skill",
            "hypothese_of_doel": "Slechtere versie",
            "nieuwe_code_of_json": "def run_capability(ctx, params):\n    return {'wrong': 0}\n",
            "test_cases_of_pytest": json.dumps([{"a": 2, "b": 3, "_expect_keys": ["sum"]}]),
            "pas_direct_toe": True,
        }
    )
    assert evo_bad["ok"] is False
    assert evo_bad["promoted"] is False
    # Original verified skill still runs cleanly!
    still_ok = hub.handle_capability_tool({"action": "run", "capability_id": "optel_test_skill", "params_json": '{"a": 7, "b": 8}'})
    assert still_ok["ok"] is True
    assert still_ok["output"]["sum"] == 15

    # Re-evolving an existing `<50ms` skill with an expanded test suite re-evaluates the reference on the new tests (no 0.999 deadlock!)
    evo2 = hub.handle_aide2_tool(
        {
            "actie": "evolueer_vaardigheid",
            "doel_pad_of_id": "optel_test_skill",
            "hypothese_of_doel": "Voeg product-sleutel toe",
            "nieuwe_code_of_json": (
                "def run_capability(ctx, params):\n"
                "    a, b = int(params.get('a', 0)), int(params.get('b', 0))\n"
                "    return {'sum': a + b, 'prod': a * b}\n"
            ),
            "test_cases_of_pytest": json.dumps([{"a": 2, "b": 3, "_expect_keys": ["sum", "prod"]}]),
            "pas_direct_toe": True,
        }
    )
    assert evo2["ok"] is True
    assert evo2["promoted"] is True

    # Dynamic provider / research / worker-program sealed paths are ALL protected from live runtime drift
    for sealed_rel in (
        "application/household_head_settings.py",
        "bootstrap/delegated_work_provider.py",
        "bootstrap/delegated_research.py",
    ):
        assert hub.aide2.is_worker_sealed_source_path(sealed_rel) is True


def test_reviewer_security_and_edge_case_regressions_192_193(tmp_path: Path) -> None:
    from eva.operations.personal_briefing_daemon import deliver_scheduled_automation_outcome

    service = _setup_service(tmp_path)
    app = create_appliance_wizard_app(service)
    client = TestClient(
        app,
        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"},
        client=("127.0.0.1", 53110),
    )
    assert client.post("/internal/v1/appliance/pair-local", json={}).status_code == 204
    hub = UniversalIntegrationHub(service.runtime_root)

    # 1. `bekende`, `gast`, or unmatched speakers NEVER leak `gezinshoofd` calendar via FastPath or `build_and_deliver_briefing`
    hh = HouseholdHeadSettings(service.runtime_root / "work" / "model-providers", owner_telegram_id=10001)
    hh.update_member_or_invite(action="upsert_member", display_name="Buurman Test", role="bekende", telegram_user_id=10009)
    assert service._fastpath.try_fast_conversational_turn("Stuur mijn weekoverzicht", owner_name="Buurman Test") is None
    assert service._fastpath.try_fast_conversational_turn("Stuur mijn weekoverzicht", owner_name="Onbekende Gast") is None

    pbs = PersonalBriefingService(service.runtime_root, hub=hub)
    with pytest.raises(PermissionError):
        pbs.build_and_deliver_briefing(kind="weekoverzicht", caller_member_id="", caller_role="gast", deliver_telegram=False)
    with pytest.raises(PermissionError):
        pbs.build_and_deliver_briefing(kind="weekoverzicht", target_person="owner-jaap", caller_member_id="", caller_role="gezin", deliver_telegram=False)

    # 2. Path traversal in `media_player_proxy` is blocked
    assert validated_ha_media_picture_path("/api/media_player_proxy/../../api/config", "http://127.0.0.1:8123") is None
    assert validated_ha_media_picture_path("/api/media_player_proxy/%2e%2e/api/config", "http://127.0.0.1:8123") is None

    # 3. `/creaties/<slug>?download=1` does NOT embed a live bearer token, and `/live-data` rejects third-party origins + scrubs Guest Mode
    hub.handle_creation_tool(
        {
            "slug": "energie-overzicht",
            "titel": "Energie Overzicht",
            "soort": "dashboard",
            "samenvatting": "Test",
            "inhoud": "<!DOCTYPE html><HTML><HEAD><title>T</title></HEAD><body>Ok</body></HTML>",
        }
    )
    view_resp = client.get("/creaties/energie-overzicht")
    assert view_resp.status_code == 200
    assert b"__EVA_LIVE_DATA_URL__" in view_resp.content
    assert view_resp.content.startswith(b"<!DOCTYPE html>")

    dl_resp = client.get("/creaties/energie-overzicht?download=1")
    assert dl_resp.status_code == 200
    assert b"__EVA_LIVE_DATA_URL__" not in dl_resp.content

    tok = make_live_data_token(service.runtime_root / "work" / "model-providers")
    evil_origin = TestClient(
        app,
        headers={"host": "127.0.0.1:8765", "origin": "https://evil.example"},
        client=("127.0.0.1", 53111),
    )
    assert evil_origin.get(f"/internal/v1/appliance/wall-dashboard/live-data?token={tok}").status_code == 403

    sandbox_iframe = TestClient(
        app,
        headers={"host": "127.0.0.1:8765", "origin": "null"},
        client=("127.0.0.1", 53112),
    )
    ok_null = sandbox_iframe.get(f"/internal/v1/appliance/wall-dashboard/live-data?token={tok}")
    assert ok_null.status_code == 200
    assert ok_null.headers.get("access-control-allow-origin") == "null"

    # Guest mode scrubs private calendar events on `/live-data`
    hub.wall_dashboard.add_event({"title": "Geheime Afspraak", "date": datetime.now(UTC).strftime("%Y-%m-%d"), "start_time": "12:00"})
    st_data = service._load_state()
    st_data["guest_mode_active"] = True
    service._save_state(st_data)
    scrubbed = sandbox_iframe.get(f"/internal/v1/appliance/wall-dashboard/live-data?token={tok}")
    assert scrubbed.status_code == 200
    assert scrubbed.json()["events"] == []
    st_data["guest_mode_active"] = False
    service._save_state(st_data)

    # 4. Long-lived `RRULE` (>5 years old daily/yearly birthday from 1965) & 15-min morning briefing catch-up window + quiet-hours interval guard
    old_ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:bday@eva\r\nDTSTART;VALUE=DATE:19651208\r\nRRULE:FREQ=YEARLY\r\nSUMMARY:Verjaardag\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:old-daily@eva\r\nDTSTART;TZID=UTC:20200101T080000Z\r\nRRULE:FREQ=DAILY\r\nSUMMARY:Dagelijkse Standup\r\nEND:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    parsed_old = parse_ics_events(old_ics, now=datetime(2026, 12, 7, 7, 0, tzinfo=UTC), days=3)
    assert any(e["summary"] == "Verjaardag" and e["date"] == "2026-12-08" for e in parsed_old)
    assert any(e["summary"] == "Dagelijkse Standup" and e["start_time"] == "09:00" for e in parsed_old)

    # Nighttime interval automation at 03:00 AM is suppressed
    night = deliver_scheduled_automation_outcome(
        service.runtime_root,
        titel="Nachtcheck",
        summary_nl="Alles ok",
        is_interval=True,
        explicit_daily=False,
        now_local=datetime(2026, 12, 7, 2, 0, tzinfo=UTC),
    )
    assert night == {"telegram_sent": False, "wall_sent": False}

    # 5. Multi-board `/wand?bord=gezin` switches cleanly back from a custom board and active board receives MCP edits
    reg = WallBoardsRegistry(service.runtime_root / "work" / "model-providers")
    reg.create_or_update_board(slug_or_title="energie", title="Energie", theme="forest-burrow")
    hub.handle_wall_dashboard_tool({"actie": "stel_stijl_in", "thema": "warm-linen", "titel": "", "indeling": "", "agenda_weergave": "", "widget": "", "zichtbaar": "", "kolom": "", "grootte": "", "naam": "", "kleur": "", "datum": "", "starttijd": "", "eindtijd": "", "entity_id": "", "verwijder": ""})
    assert reg.store_for_slug("energie")[1].load()["theme"] == "warm-linen"
    assert reg.store_for_slug("gezin")[1].load()["theme"] != "warm-linen"
    back = reg.select_board("gezin")
    assert back["ok"] is True and back["navigate_url"] == "/wand?bord=gezin"
    assert client.get("/internal/v1/appliance/wall-dashboard/snapshot?bord=gezin").json()["active_board"] == "gezin"


def test_new_route_shares_geocode_cache_read_but_merges_fresh_changes(tmp_path, monkeypatch):
    from unittest.mock import patch
    from eva.operations import personal_calendar_routes as travel

    now = 4_000_000.0
    monkeypatch.setattr(travel.time_mod, "time", lambda: now)
    data = {"geocode": {
        "locatie een": {"lat": 52.0, "lon": 6.0, "label": "Locatie Een", "ts": now},
        "locatie twee": {"lat": 52.1, "lon": 6.1, "label": "Locatie Twee", "ts": now},
    }, "routes": {}, "weather": {}}
    cache_path = tmp_path / "travel-route-cache.json"
    cache_path.write_text(json.dumps(data), encoding="utf-8")
    calls = []

    def fixture(url):
        calls.append(url)
        assert "router.project-osrm.org/route/v1/driving/6.0,52.0;6.1,52.1?" in url
        current = json.loads(cache_path.read_text(encoding="utf-8"))
        current["weather"]["other"] = {"ts": now, "available": True}
        cache_path.write_text(json.dumps(current), encoding="utf-8")
        return {"routes": [{"duration": 900, "distance": 13800}]}

    provider = TravelRouteProvider(tmp_path, http_get_json=fixture)
    with patch.object(provider, "_load_cache", wraps=provider._load_cache) as reads:
        route = provider.estimate_route(" locatie   een ", "Locatie Twee")
        assert route is not None and route["duration_min"] == 15
        assert reads.call_count == 2 and len(calls) == 1
        assert json.loads(cache_path.read_text(encoding="utf-8"))["weather"]["other"]["available"]
        reads.reset_mock()
        assert provider.estimate_route("locatie een", "locatie twee") == route
        assert reads.call_count == 1 and len(calls) == 1


def test_new_route_refreshes_expired_geocode_through_existing_provider(tmp_path, monkeypatch):
    from eva.operations import personal_calendar_routes as travel

    now = 4_000_000.0
    monkeypatch.setattr(travel.time_mod, "time", lambda: now)
    data = {"geocode": {
        "locatie een": {"lat": 52.0, "lon": 6.0, "label": "Locatie Een", "ts": now},
        "locatie twee": {"lat": 40.1, "lon": 2.1, "label": "Oud", "ts": now - 30 * 86400},
    }}
    (tmp_path / "travel-route-cache.json").write_text(json.dumps(data), encoding="utf-8")
    calls = []

    def fixture(url):
        calls.append(url)
        if "nominatim" in url:
            assert "Locatie+Twee" in url
            return [{"lat": "52.1", "lon": "6.1", "name": "Nieuw"}]
        assert "router.project-osrm.org/route/v1/driving/6.0,52.0;6.1,52.1?" in url
        return {"routes": [{"duration": 900, "distance": 13800}]}

    route = TravelRouteProvider(tmp_path, http_get_json=fixture).estimate_route("Locatie Een", "Locatie Twee")
    assert route is not None and route["destination"] == "Nieuw"
    assert len(calls) == 2


def test_forecast_uses_fresh_geocode_in_same_cache_read(tmp_path, monkeypatch):
    from unittest.mock import patch
    from eva.operations import personal_calendar_routes as travel

    now = 4_000_000.0
    monkeypatch.setattr(travel.time_mod, "time", lambda: now)
    data = {"geocode": {"teststad": {"lat": 52.1, "lon": 6.1, "label": "Teststad", "ts": now}}}
    cache_file = tmp_path / "travel-route-cache.json"
    cache_file.write_text(json.dumps(data), encoding="utf-8")
    calls = []

    def fixture(url):
        calls.append(url)
        assert "/v1/forecast?latitude=52.1&longitude=6.1&" in url
        current = json.loads(cache_file.read_text(encoding="utf-8"))
        current["routes"] = {"other": {"ts": now, "ok": True}}
        cache_file.write_text(json.dumps(current), encoding="utf-8")
        return {"current": {"temperature_2m": 8.3, "weather_code": 61}}

    provider = TravelRouteProvider(tmp_path, http_get_json=fixture)
    with patch.object(provider, "_load_cache", wraps=provider._load_cache) as reads:
        weather = provider.fetch_weather_for_location(" Teststad ")
        assert weather["temperature_c"] == 8.3 and weather["source"] == "open_meteo"
        assert reads.call_count == 2 and len(calls) == 1
        assert json.loads(cache_file.read_text(encoding="utf-8"))["routes"]["other"]["ok"]
        reads.reset_mock()
        assert provider.fetch_weather_for_location("Teststad") == weather
        assert reads.call_count == 1 and len(calls) == 1
        reads.reset_mock()
        ha = provider.fetch_weather_for_location("Teststad", prefer_ha=True,
            ha_weather={"available": True, "temperature": 10, "condition": "bewolkt"})
        assert ha["source"] == "home_assistant"
        assert reads.call_count == 0 and len(calls) == 1


def test_forecast_refreshes_expired_geocode_through_same_provider(tmp_path, monkeypatch):
    from eva.operations import personal_calendar_routes as travel

    now = 4_000_000.0
    monkeypatch.setattr(travel.time_mod, "time", lambda: now)
    old = {"geocode": {"teststad": {"lat": 47.1, "lon": 4.1, "label": "Oud", "ts": now - 30 * 86400}}}
    (tmp_path / "travel-route-cache.json").write_text(json.dumps(old), encoding="utf-8")
    calls = []

    def fixture(url):
        calls.append(url)
        if "nominatim" in url:
            return [{"lat": "52.1", "lon": "6.1", "name": "Nieuw"}]
        assert "/v1/forecast?latitude=52.1&longitude=6.1&" in url
        return {"current": {"temperature_2m": 8.3, "weather_code": 61}}

    result = TravelRouteProvider(tmp_path, http_get_json=fixture).fetch_weather_for_location("Teststad")
    assert result["location"] == "Nieuw" and len(calls) == 2
