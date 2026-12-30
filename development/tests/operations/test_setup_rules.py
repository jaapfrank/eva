"""Direct regression checks for the native appliance installation boundaries."""
import hashlib

import pytest

from eva.application.task_runtime import engine
from eva.operations import appliance_setup as setup


def test_repeated_settings_read_does_not_probe_hardware_or_network(tmp_path, monkeypatch):
    service = object.__new__(setup.ApplianceSetupService)
    service.runtime_root = tmp_path
    monkeypatch.setattr(service, "_state_path", lambda: tmp_path / "state.json")
    (tmp_path / "state.json").write_text(
        '{"hardware":{"tier":"compact"},"modules":{"mail":{"enabled":true},"fake":{}},'
        '"awakening_turns":true,"guest_mode_active":"false"}', encoding="utf-8"
    )
    (tmp_path / "state.json").chmod(0o600)
    for name in ("_host_capacity", "_detect_lan_ipv4s", "_detect_host_hardware"):
        monkeypatch.setattr(setup, name, lambda: pytest.fail("unnecessary host probe"))
    state = service._load_state()
    assert state["hardware"]["tier"] == "compact" and state["modules"]["mail"]["enabled"]
    assert state["awakening_turns"] == 0 and state["guest_mode_active"] is False
    assert "fake" not in state["modules"]


def test_token_and_connection_details_stay_out_of_public_setup_fields():
    native = engine()
    key = "test-token-for-fixture-only"
    settings = {}
    path, token, owner = native.setup_module(
        "telegram", settings, {"bot_token": key, "owner_user_id": "123"}, None
    )
    assert (path, token, owner) == ("telegram-bot-token", key, "123")
    assert key not in str(settings) and settings["verified"] is False
    with pytest.raises(setup.ApplianceSetupError):
        native.setup_module("telegram", {}, {"bot_token": "bad"}, None)
    with pytest.raises(setup.ApplianceSetupError):
        native.setup_budget({"hardware": {}, "model": {}}, {"monthly_spend_eur": "nan"})


def test_satellite_binding_reuse_revocation_and_research_sync():
    native = engine()
    ids = dict(tenant_id="t", installation_id="i", principal_id="p", binding_id="b")
    state = {"ids": ids}
    rows = native.setup_satellites([
        {"satellite_id": "assist_satellite.LIVING", "device_id": "a" * 32},
        {"satellite_id": "assist_satellite.study", "device_id": "a" * 32},
        {"satellite_id": "switch.invalid"},
    ], False, hashlib.md5)
    assert len(rows) == 2 and rows[0]["device_id"] != rows[1]["device_id"]

    def policy(previous, enabled=True):
        return native.setup_voice_policy(
            state, rows, previous, enabled, "id", "hash", "fallback",
            "2026-04-01", "2026-03-31", "2027-04-01", "2026-05-01",
        )

    initial, changed = policy(None)
    assert changed and initial["policy_version"] == 1
    assert policy(initial) == (initial, False)
    revoked, changed = policy(initial, False)
    assert changed and revoked["policy_version"] == 2
    research = native.setup_research_policy(initial, "i", "v1", "provider", "budget", None)
    updated = native.setup_research_policy(revoked, "", "v2", "", "", research)
    assert updated["state"] == "revoked" and updated["household_policy_sha256"] == "v2"
    assert updated["resource_budget_sha256"] == "budget" and research["state"] == "enabled"


def test_pipeline_respects_configured_voice_and_prefers_eva_recognition():
    states = [
        {"entity_id": "stt.whisper"},
        {"entity_id": "stt.eva"},
        {"entity_id": "tts.english"},
        {"entity_id": "tts.dutch", "attributes": {"supported_languages": ["nl-NL"]}},
        {"entity_id": "wake_word.local", "attributes": {"wake_words": [{"id": "Hey Eva"}]}},
    ]
    pipelines = {"pipelines": [
        {"id": "a", "name": "Eva", "stt_engine": "old", "tts_engine": "existing"},
        {"id": "b", "name": "Other"},
    ], "preferred_pipeline": "b"}
    update, fallback = engine().setup_pipeline(states, pipelines, "conversation.eva2", "nl", [])
    assert update["pipeline_id"] == "a" and update["tts_engine"] == "existing"
    assert update["stt_engine"] == "stt.eva" and update["wake_word_id"] == "Hey Eva"
    assert fallback["tts_engine"] == "tts.dutch" and "pipeline_id" not in fallback
    assert [update["id"], fallback["id"]] == [2, 3]


def test_screen_inventory_prefers_kitchen_and_suppresses_duplicate_cameras():
    native = engine()
    inventory = {"cameras": [], "display_entities": []}
    native.setup_camera_discovery(inventory, [
        {"entity_id": "camera.gang"},
        {"entity_id": "camera.k", "attributes": {"friendly_name": "Keuken"}},
        {"entity_id": "camera.v", "state": "unavailable"},
    ], "")
    native.setup_camera_discovery(inventory, [{"id": "other", "name": "keuken"}], "unifi")
    screen = native.setup_screen({}, inventory, "127.0.0.1", "http://localhost")
    assert screen["camera_entity_id"] == "camera.k"
    assert len(screen["available_cameras"]) == 2


def test_provider_enable_disable_and_principal_bindings():
    native = engine()
    key = "EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST"
    env = {"KEEP": "1", key: "old"}
    contacts = [{"role": "owner", "telegram_user_id": 41, "principal_id": "alice"},
                {"role": "guest", "principal_id": "guest"}]
    state = {"ids": {"principal_id": "alice"}, "modules": {
        "telegram": {"enabled": True}, "voice": {"devices": {"a": "first"}},
        "smart_home": {"enabled": True, "url": "http://ha"}, "mail": {},
    }}
    files = {"telegram-bot-token": "/bot", "home-assistant-token": "/ha"}
    assert native.setup_providers(env, state, files, contacts, "calendar")
    assert env["EVA_TELEGRAM_PROACTIVE_CHAT_ID"] == "41" and key not in env
    members = [{"status": "active", "role": "gezin", "principal_id": "family"},
               {"status": "disabled", "role": "gezin", "principal_id": "former"}]
    ids = native.setup_principals(
        state, contacts, members, {"devices": {"a": "old", "b": "second"}}, ["third"], hashlib.sha256
    )
    expected = ["alice", "family", "household-device:first", "household-device:second", "household-device:third"]
    assert ids.split(",") == sorted(hashlib.sha256(v.encode()).hexdigest() for v in expected)
    assert not native.setup_providers(env, state, {}, contacts, "calendar")
    assert env == {"KEEP": "1", "EVA_EXTERNAL_PROVIDERS_DISABLED": "telegram_contacts,home_assistant,agentmail"}


def test_workers_can_be_switched_off_without_erasing_other_services():
    env = {"KEEP": "1"}
    engine().setup_workers(env, "/lease", "/work")
    assert env["EVA_HOUSEHOLD_WORK_CONFIG_FILE"] == "/work"
    engine().setup_workers(env, None, None)
    assert env == {"KEEP": "1"}


def test_private_link_consumes_only_private_messages_from_the_sender():
    from types import SimpleNamespace
    session = SimpleNamespace(token="fixture", bot_username="fixture_bot", person_name="A", role="owner")
    msg = {"text": "/start@fixture_bot fixture", "from": {"id": 42, "username": "abc"}}
    updates = [
        {"update_id": 3, "message": dict(msg, chat={"type": "group", "id": 42})},
        {"update_id": 4, "message": dict(msg, chat={"type": "private", "id": 1})},
    ]
    assert engine().setup_magic_update(updates, session, None) == (5, None)
    updates.append({"update_id": 5, "message": dict(msg, chat={"type": "private", "id": 42})})
    assert engine().setup_magic_update(updates, session, None) == (
        6, {"uid": 42, "person_name": "A", "role": "owner", "tg_username": "abc"}
    )


def test_stale_member_ids_never_fall_back_to_owner_by_name():
    member = dict(display_name="Anne", member_id="id", status="active", role="gezinshoofd")
    evidence = dict(display_name="Anne", status="household_voice_candidate")
    resolve = engine().setup_audience
    assert resolve(evidence, [member]) == ("owner", None)
    assert resolve(evidence, [member, dict(member, member_id="other")]) == ("guest", None)
    assert resolve(dict(evidence, member_id="old"), [member]) == ("guest", None)
    assert resolve(dict(evidence, matched=False), [member]) == ("guest", None)
    path, body = engine().setup_turn("Hi", "guest", None, evidence, True)
    assert path.endswith("/room-respond") and body == {"text": "Hi", "audience_mode": "guest"}


def test_installation_voice_intents_separate_drafts_and_effects():
    intent = engine().setup_module_intent
    assert intent("Koppel de Hey Eva speakers") == {"kind": "connect_ha_hey_eva"}
    assert intent("Maak een script voor het koppelen van de Hey Eva speakers") is None
    assert intent("Zet de spraakmodule uit") == {
        "kind": "toggle_module", "module_id": "voice", "enabled": False
    }
    assert engine().setup_panel("Verbind UniFi Protect en wifi")[2]["required"] == [
        "unifi_network", "unifi_protect"
    ]


def test_notification_retention_and_duplicate_suppression():
    ring = []
    for index in range(40):
        _, ring = engine().setup_broadcast(ring, {"text": "ok"}, str(index), index + 10, False)
    assert len(ring) == 32
    _, ring = engine().setup_broadcast(ring, {"text": "duplicate"}, "39", 55, False)
    assert ring[-1]["text"] == "ok"
    visible = engine().setup_messages(ring, [ring[-1], {"id": "door", "created_ms": 56}], 40)
    assert len(visible) == 11 and visible[-1]["id"] == "door"


def test_household_rules_use_one_case_insensitive_limit():
    profile = engine().setup_house_profile(
        {"custom_rules": "- Even stil\n• EVEN stil"}, {}, "A", [],
        {"eva_profile": {"household_rules": ["Even stil", "Extra"]}}, [],
        ["Extra", "Home Assistant: oud"], "", False, True, None
    )
    assert profile["household_rules"][3:] == ["Even stil", "Extra"]
    assert "oud" not in profile["household_rules"]


def test_welcome_card_never_projects_the_link_secret():
    rec = engine().setup_welcome({"role": "gast", "member_name": "  A   B "}, "a" * 64, "now", 1)
    assert rec["expires_epoch"] == 172801
    visible = engine().setup_greeting(rec, {}, {})
    assert visible["member_name"] == "A B" and "token_sha256" not in visible
    assert "a" * 64 not in str(visible)


def test_camera_selection_uses_aliases_and_caps_other_cameras():
    n = engine()
    cameras = [{"label": "Kitchen", "entity_id": "camera.k"}] + [
        {"entity_id": f"camera.outside_{i}", "label": f"Outside {i}"} for i in range(8)
    ]
    status = {"camera_entity_id": "camera.k", "available_cameras": cameras}
    assert n.setup_camera_mode("keuken", "Beschrijf dit") == "single"
    assert n.setup_camera_plan(status, "single", "keuken", "", {})["entity_id"] == "camera.k"
    mode = n.setup_camera_mode("andere", "")
    plan = n.setup_camera_plan(status, mode, "", "", {"camera_entity_id": "camera.k"})
    assert mode == "other" and plan["targets"] == cameras[1:6]
    missing = n.setup_camera_plan(status, "single", "zolder", "", {})["response"]
    assert missing["model"] == "local" and "zolder" in missing["summary_nl"]


def test_speech_policy_projection_keeps_token_out_of_public_state():
    voice = {}
    cfg = {"configured": True, "entry_id": "linked", "pipeline_synced": True, "token": "private"}
    result = engine().setup_voice_receipt(
        voice, "http://host", "http://home", True, "ok", [{"name": "Woonkamer"}], cfg, "now"
    )
    assert result["ha_auto_configured"] and voice["ha_entry_id"] == "linked"
    assert "private" not in repr((result, voice))
    assert "Woonkamer" in result["detail"]


def test_administrator_toggle_never_forwards_unknown_fields():
    action, args = engine().setup_action(
        {"operation": "zet_uit", "module": "spraak", "enabled": True, "unexpected": 1}, {}
    )
    assert action == "toggle"
    assert args == {"module_id": "voice", "enabled": False, "skip_core_restart": True}
    with pytest.raises(setup.ApplianceSetupError):
        engine().setup_action({"operation": "unknown"}, {})


def test_draft_personality_overrides_keep_intent_and_unicode_boundaries():
    settings = engine().setup_character(
        {"personality_axes": {"energy": "levendig", "proactivity": "quiet"}, "persona_note": "é" * 300},
        setup.CHARACTER_PRESETS[0], "warm_huisgenoot", "nl-NL"
    )
    assert settings["proactivity"] == "quiet"
    assert "energiek" in settings["temperament"]
    assert settings["persona_note"] == "é" * 280


def test_late_telegram_update_cannot_link_replaced_session(tmp_path, monkeypatch):
    from threading import Lock

    service = object.__new__(setup.ApplianceSetupService)
    service.runtime_root = tmp_path
    service.dry_run_apply = True
    service._lock = Lock()
    service._clock = lambda: 100.0
    session = setup._TelegramMagicLinkSession(
        token="old", bot_username="fixture_bot", person_name="A", role="owner",
        deep_link="https://t.me/fixture_bot?start=old", qr_svg="", expires_at=101.0,
    )
    service._telegram_magic = session

    def late_update(*args, **kwargs):
        session.stop_flag = True
        service._telegram_magic = None
        return {"result": [{"update_id": 1, "message": {
            "text": "/start old", "chat": {"type": "private", "id": 42}, "from": {"id": 42}
        }}]}

    monkeypatch.setattr(service, "_telegram_api_post", late_update)
    monkeypatch.setattr(service, "_complete_telegram_magic_link", lambda **kw: pytest.fail("stale link"))
    service._poll_telegram_magic_updates(session, "synthetic")
    assert session.status == "waiting"
