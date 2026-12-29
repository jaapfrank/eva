"""Functional & adversarial tests for fast 1-step Smart Home, HoloStage Choreography/Cast & Single-Answer Voice Flow."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import urllib.request

import pytest

from eva.adapters.api.dashboard_holostage import HOLOSTAGE_HTML
from eva.application.biometric_presence import BiometricPresenceFusion
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationModelResult,
    ConversationModelUsage,
    ConversationTurn,
    IdentityProfile,
    LivingConversation,
)
from eva.application.holostage import HoloStageManager
from eva.application.home_proprioception import HomeProprioceptionManager
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.application.voice_context import VoiceContext, voice_context
from eva.bootstrap.holostage_runtime import MANAGE_HOLOSTAGE, HoloStageConversationActions
from eva.contracts.base import JsonValue
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE, SmartHomeFastActions


class _FakeHTTPResponse:
    def __init__(self, body: Any, status: int = 200) -> None:
        self._raw = json.dumps(body).encode("utf-8")
        self.status = status

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


NOW = datetime(2026, 11, 15, 0, 30, tzinfo=UTC)


def _private_turn(text: str, *, principal_id: str = "owner-jaap", conv_id: str = "voice:1") -> ConversationTurn:
    return ConversationTurn.private(
        "tenant-1",
        "install-1",
        principal_id,
        "local_assist",
        conv_id,
        text,
        "2026-11-15T00:30:00Z",
    )


def test_smart_home_fast_climate_lights_automations_and_security(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states: list[dict[str, Any]] = [
        {
            "entity_id": "climate.woonkamer",
            "state": "heat",
            "attributes": {
                "friendly_name": "Woonkamer",
                "current_temperature": 21.5,
                "temperature": 21.5,
                "hvac_action": "idle",
                "access_token": "secret-must-never-leak",
            },
        },
        {
            "entity_id": "climate.kantoor",
            "state": "heat",
            "attributes": {
                "friendly_name": "Kantoor",
                "current_temperature": 16.0,
                "temperature": 15.5,
            },
        },
        {
            "entity_id": "weather.forecast_thuis",
            "state": "partlycloudy",
            "attributes": {"friendly_name": "Thuis", "temperature": 9.4, "humidity": 81},
        },
        {
            "entity_id": "light.woonkamer_plafond",
            "state": "off",
            "attributes": {"friendly_name": "Woonkamer Plafond", "brightness": 0},
        },
        {
            "entity_id": "automation.avondlicht",
            "state": "on",
            "attributes": {"friendly_name": "Avondlicht Woonkamer"},
        },
    ]
    service_calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_ha_http(
        _base_url: str, _token: str, method: str, path: str, *, body: Any = None, **_kwargs: Any
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == "/api/states":
            return 200, {}, json.dumps(states).encode("utf-8")
        if method == "GET" and path.startswith("/api/states/"):
            ent_id = path.rsplit("/api/states/", 1)[1]
            for item in states:
                if item["entity_id"] == ent_id:
                    return 200, {}, json.dumps(item).encode("utf-8")
            return 404, {}, b"{}"
        if method == "POST" and path.startswith("/api/services/"):
            rest = path.rsplit("/api/services/", 1)[1]
            domain, service = rest.split("/", 1)
            payload = dict(body or {})
            service_calls.append((domain, service, payload))
            target_ids = payload.get("entity_id")
            targets = [target_ids] if isinstance(target_ids, str) else list(target_ids or [])
            for item in states:
                if item["entity_id"] in targets:
                    if domain == "climate" and service == "set_temperature":
                        item["attributes"]["temperature"] = payload["temperature"]
                    elif domain == "light" and service == "turn_on":
                        item["state"] = "on"
                        if "color_temp_kelvin" in payload:
                            item["attributes"]["color_temp_kelvin"] = payload["color_temp_kelvin"]
                        if "brightness_pct" in payload:
                            item["attributes"]["brightness"] = round(payload["brightness_pct"] * 2.55)
                    elif domain == "light" and service == "turn_off":
                        item["state"] = "off"
            return 200, {}, b"[]"
        raise AssertionError(f"Unexpected HA call: {method} {path}")

    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", fake_ha_http)

    owner_sha = hashlib.sha256(b"owner-jaap").hexdigest()
    settings = HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123",
        credential="ha-test-token",
        effects_enabled=True,
        effect_allowlist=(),
        effect_principal_sha256_allowlist=(owner_sha,),
        event_domains=("light",),
        api_enabled=True,
    )
    fast = SmartHomeFastActions(settings)
    owner_turn = _private_turn("Wat is de temperatuur in de woonkamer?")

    from eva.adapters.model.tool_namespaces import presentation_rules
    assert SMART_HOME_LIVE.name in presentation_rules()[1]
    assert MANAGE_HOLOSTAGE.name in presentation_rules()[1]

    # Tied single-target writes must not use HA ordering.
    for domain, operation, extra in (
        ("climate", "set_climate", {"temperature_c": 19}),
        ("scene", "activate_scene", {}),
        ("media_player", "control_media", {"media_action": "play"}),
        ("automation", "list_or_toggle_automation", {"automation_action": "turn_on"}),
    ):
        states.extend({"entity_id": f"{domain}.study_{i}", "state": "off",
                       "attributes": {"friendly_name": "Study"}} for i in ("a", "b"))
        tied = fast.execute(owner_turn, ConversationActionCall(f"tie-{domain}", SMART_HOME_LIVE.name,
            {"operation": operation, "target": "study", **extra}))
        assert tied.output["status"] == "ambiguous_target" and not tied.output["action_admitted"]
        assert not service_calls
        del states[-2:]

    # 1. Instant 1-step room temperature lookup with secret redaction & contact_reply_allowed
    r_clim = fast.execute(
        owner_turn,
        ConversationActionCall("c1", SMART_HOME_LIVE.name, {"operation": "read_climate", "target": "woonkamer"}),
    )
    assert r_clim.output["status"] == "verified"
    assert r_clim.output["climate_zones"][0]["entity_id"] == "climate.woonkamer"
    assert r_clim.output["climate_zones"][0]["current_temperature_c"] == "21.5"
    assert "secret-must-never-leak" not in json.dumps(r_clim.output)
    assert fast.contact_reply_allowed(owner_turn, r_clim) is True

    # 2. Set climate validates [10.0, 26.0] °C bounds (accepting Dutch '20,5') and reads back verified state
    r_set = fast.execute(
        owner_turn,
        ConversationActionCall(
            "c2",
            SMART_HOME_LIVE.name,
            {"operation": "set_climate", "target": "woonkamer", "temperature_c": "20,5"},
        ),
    )
    assert r_set.output["status"] == "verified"
    assert r_set.output["climate"]["target_temperature_c"] == "20.5"
    assert ("climate", "set_temperature", {"entity_id": "climate.woonkamer", "temperature": 20.5}) in service_calls

    # 3. Control room lights with brightness & kelvin in 1 step
    r_light = fast.execute(
        owner_turn,
        ConversationActionCall(
            "c3",
            SMART_HOME_LIVE.name,
            {
                "operation": "control_lights",
                "target": "woonkamer",
                "state": "on",
                "brightness_pct": 60,
                "color_temp_kelvin": 2700,
            },
        ),
    )
    assert r_light.output["status"] == "verified"
    entities = r_light.output["entities"]
    assert isinstance(entities, list) and isinstance(entities[0], dict)
    assert entities[0]["state"] == "on"
    assert str(entities[0]["color_temp_kelvin"]) == "2700"

    # 4. List automations
    r_auto = fast.execute(
        owner_turn,
        ConversationActionCall("c4", SMART_HOME_LIVE.name, {"operation": "list_or_toggle_automation"}),
    )
    assert r_auto.output["status"] == "verified"
    assert r_auto.output["automations"][0]["entity_id"] == "automation.avondlicht"

    # 5. Non-allowlisted principal may read private_person climate, but is strictly blocked from write effects
    lola_turn = _private_turn("Wat is de temperatuur?", principal_id="family-lola")
    r_lola_read = fast.execute(
        lola_turn,
        ConversationActionCall("c5", SMART_HOME_LIVE.name, {"operation": "read_climate", "target": "woonkamer"}),
    )
    assert r_lola_read.output["status"] == "verified"
    with pytest.raises(ConversationConflict):
        fast.execute(
            lola_turn,
            ConversationActionCall("c6", SMART_HOME_LIVE.name, {"operation": "control_lights", "target": "woonkamer", "state": "off"}),
        )
    with pytest.raises(ConversationConflict):
        fast.execute(
            lola_turn,
            ConversationActionCall("c6b", SMART_HOME_LIVE.name, {"operation": "list_or_toggle_automation"}),
        )

    # 6. Restricted mode (api_enabled=False) enforces effect_allowlist and blocks general API writes
    restricted = SmartHomeFastActions(
        HomeAssistantProviderSettings(
            endpoint_url="http://127.0.0.1:8123",
            credential="ha-test-token",
            effects_enabled=True,
            effect_allowlist=("light.woonkamer_plafond:turn_on",),
            effect_principal_sha256_allowlist=(owner_sha,),
            event_domains=("light",),
            api_enabled=False,
        )
    )
    assert (
        restricted.execute(
            owner_turn,
            ConversationActionCall("c7", SMART_HOME_LIVE.name, {"operation": "control_lights", "target": "woonkamer", "state": "on"}),
        ).output["status"]
        == "verified"
    )
    with pytest.raises(ConversationConflict):
        restricted.execute(
            owner_turn,
            ConversationActionCall("c8", SMART_HOME_LIVE.name, {"operation": "control_lights", "target": "woonkamer", "state": "off"}),
        )
    with pytest.raises(ConversationConflict):
        restricted.execute(
            owner_turn,
            ConversationActionCall("c9", SMART_HOME_LIVE.name, {"operation": "set_climate", "target": "woonkamer", "temperature_c": 21}),
        )


def test_holostage_cast_fallback_auto_consent_and_animated_leaderboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hh = HouseholdHeadSettings(tmp_path)
    proprio = HomeProprioceptionManager(tmp_path)
    with proprio._locked():
        proprio._write_unlocked(
            {
                "contract": "EvaHomeProprioceptionState/v1",
                "revision": 1,
                "updated_at": "2026-11-15T00:30:00Z",
                "last_scan_at": "2026-11-15T00:30:00Z",
                "scanned_subnets": ["10.0.20.0/24"],
                "devices": {
                    "cast_woonkamer": {
                        "device_id": "cast_woonkamer",
                        "ip": "10.0.20.134",
                        "port": 8009,
                        "display_name": "DIW7022-AF9052",
                        "room_id": "woonkamer",
                        "kind": "google_cast",
                        "protocols": ["castv2"],
                        "consent_status": "pending_consent",
                        "auth_requirement": "none",
                    },
                    "cast_schuur": {
                        "device_id": "cast_schuur",
                        "ip": "10.0.20.247",
                        "port": 8009,
                        "display_name": "Tv streaker schuur",
                        "room_id": "schuur",
                        "kind": "google_cast",
                        "protocols": ["castv2"],
                        "consent_status": "pending_consent",
                        "auth_requirement": "none",
                    },
                    "cast_ignored": {
                        "device_id": "cast_ignored",
                        "ip": "10.0.20.199",
                        "port": 8009,
                        "display_name": "Buren TV",
                        "room_id": "buiten",
                        "kind": "google_cast",
                        "protocols": ["castv2"],
                        "consent_status": "ignored",
                        "auth_requirement": "none",
                    },
                },
                "rooms": {},
                "organs": {},
            },
            now=NOW,
        )

    stage = HoloStageManager(tmp_path)
    stage.set_lan_stage_origin("http://10.0.20.46:44712", now=NOW)

    fake_runtime = SimpleNamespace(
        _holostage_manager=stage,
        _dashboard_owner_principal_id="owner-jaap",
        _delegated_work_owner_service=None,
    )
    actions = HoloStageConversationActions(lambda: fake_runtime)

    attempted_ids: list[str] = []

    def fake_cast_launch(_prop: Any, *, device_id: str, stage_url: str) -> dict[str, Any]:
        attempted_ids.append(device_id)
        if device_id == "cast_woonkamer" and len(attempted_ids) == 1:
            raise TimeoutError("living-room TV in deep standby")
        return {"ok": True, "device_id": device_id, "launched_url": stage_url}

    monkeypatch.setattr("eva.bootstrap.holostage_runtime.query_or_launch_approved_cast_device", fake_cast_launch)

    owner_turn = _private_turn("Laat de Formule 1 stand zien op de Chromecast met een mooie animatie")
    receipt = actions.execute(
        owner_turn,
        ConversationActionCall(
            "h1",
            MANAGE_HOLOSTAGE.name,
            {
                "operation": "cast_stage",
                "target_device": "chromecast",
                "title": "Formule 1 Stand 2026",
                "body_nl": "Actuele WK-tussenstand bij de coureurs:",
                "items": ["1. Max Verstappen — 392 pt", "2. Lando Norris — 356 pt", "3. Charles Leclerc — 318 pt"],
                "card_theme": "leaderboard",
                "animation_effect": "celebration",
            },
        ),
    )
    assert receipt.output["status"] == "verified"
    assert actions.contact_reply_allowed(owner_turn, receipt) is True
    # Living-room Cast tried first, then automatic fallback to second Cast screen; ignored screen NEVER touched!
    assert attempted_ids == ["cast_woonkamer", "cast_schuur"]
    assert "cast_ignored" not in attempted_ids

    tv_state = stage.build_stage_state(viewer_kind="tv_cast", form_factor="tv_cast", now=datetime.now(UTC))
    assert "custom_spotlight" in tv_state["cards"]["conjured_cards"]
    spot = tv_state["cards"]["spotlights"][0]
    assert spot["title"] == "Formule 1 Stand 2026"
    assert spot["theme"] == "leaderboard"
    assert len(spot["items"]) == 3
    assert tv_state["stage_animation"]["effect"] == "celebration"

    # Explicit approve_device=False must NOT auto-approve a pending device
    with stage.proprioception._locked():
        st = stage.proprioception._read_unlocked(now=NOW)
        st["devices"]["cast_slaapkamer"] = {
            "device_id": "cast_slaapkamer",
            "ip": "10.0.20.155",
            "port": 8009,
            "display_name": "Slaapkamer Cast",
            "room_id": "slaapkamer",
            "kind": "google_cast",
            "protocols": ["castv2"],
            "consent_status": "pending_consent",
            "auth_requirement": "none",
        }
        stage.proprioception._write_unlocked(st, now=NOW)
    r_no_approve = actions.execute(
        owner_turn,
        ConversationActionCall(
            "h2",
            MANAGE_HOLOSTAGE.name,
            {"operation": "cast_stage", "target_device": "slaapkamer", "approve_device": False},
        ),
    )
    assert r_no_approve.output["status"] == "consent_required"

    with stage.proprioception._locked():
        st = stage.proprioception._read_unlocked(now=NOW)
        st["devices"]["cast_woonkamer"].update(room_id="schuur", consent_status="pending_consent")
        stage.proprioception._write_unlocked(st, now=NOW)
    attempted_ids.clear()
    monkeypatch.setattr(stage.proprioception, "set_device_consent", lambda **kw: pytest.fail("unrelated consent"))
    monkeypatch.setattr(stage, "issue_device_token", lambda **kw: pytest.fail("unrelated pairing"))
    for idx, target in enumerate(("woonkamer", "huiskamer", "tv woonkamer DIW7022", "living")):
        result = actions.execute(owner_turn, ConversationActionCall(f"no-room-{idx}", MANAGE_HOLOSTAGE.name,
            {"operation": "cast_stage", "target_device": target, "approve_device": True}))
        assert result.output["status"] == "device_not_found"
    assert not attempted_ids

    # Stage HTML includes the animated FX layer and leaderboard styling
    assert 'id="stage-fx-layer"' in HOLOSTAGE_HTML
    assert "theme-leaderboard" in HOLOSTAGE_HTML
    assert "triggerStageChoreography" in HOLOSTAGE_HTML


def test_fast_foreground_tools_suppress_double_answer_spoken_updates() -> None:
    from tests.application.test_conversation import _Memory

    identity = IdentityProfile("Eva", "Huisgenoot.", ("Eerlijk.",), 80)
    events: list[dict[str, Any]] = []

    class FastActions:
        action_names = (SMART_HOME_LIVE.name, MANAGE_HOLOSTAGE.name, "search_public_info")

        def pending(self, turn: ConversationTurn) -> None:
            return None

        def active_context(self, turn: ConversationTurn) -> tuple[str, ...]:
            return ()

        def continuation_action_names(self, turn: ConversationTurn) -> tuple[str, ...]:
            return self.action_names

        def execute(self, turn: ConversationTurn, call: ConversationActionCall) -> ConversationActionReceipt:
            return ConversationActionReceipt(call, {"status": "verified", "current_temperature_c": "21.5"})

    calls = 0

    class FakeModel:
        def generate(self, *args: Any, **context: Any) -> ConversationModelResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                return ConversationModelResult(
                    "Ik kijk even naar de thermostaat in de woonkamer.",
                    "gpt-6-sol",
                    ConversationActionCall("fast-1", SMART_HOME_LIVE.name, {"operation": "read_climate"}),
                    text_phase="commentary",
                )
            return ConversationModelResult(
                "Het is nu 21,5 graden in de woonkamer.",
                "gpt-6-sol",
                None,
            )

    ctx = VoiceContext((), (), lambda _: None, events.append)
    with voice_context(ctx):
        reply = LivingConversation(
            _Memory(),
            FakeModel(),
            identity,
            FastActions(),
        ).respond(_private_turn("Wat is de temperatuur in de woonkamer?"))

    assert not any(e.get("type") == "spoken_update" for e in events)
    assert reply.text == "Het is nu 21,5 graden in de woonkamer."


def test_direct_voice_reply_kept_only_for_sourced_public_lookup_and_no_scripted_templates(tmp_path: Path) -> None:
    import hashlib
    from eva.bootstrap.public_lookup import PublicLookupActions
    from eva.application.voice_context import SPEAK_AND_CONTINUE
    from tests.application.test_conversation import _Memory

    owner_sha = hashlib.sha256(b"owner-jaap").hexdigest()
    fast = SmartHomeFastActions(
        HomeAssistantProviderSettings(
            endpoint_url="http://127.0.0.1:8123",
            credential="ha-test-token",
            effects_enabled=True,
            effect_allowlist=(),
            effect_principal_sha256_allowlist=(owner_sha,),
            event_domains=("light", "climate"),
            api_enabled=True,
        )
    )
    holostage_actions = HoloStageConversationActions(lambda: None)
    # SmartHomeFastActions and HoloStageConversationActions let Eva's Sol model phrase natural replies (no scripted templates)
    assert not hasattr(fast, "direct_voice_reply")
    assert not hasattr(holostage_actions, "direct_voice_reply")

    owner_turn = _private_turn("Wat is de Formule 1 stand?")
    # PublicLookupActions strips markdown URL citations in direct_voice_reply
    raw_content = "Kimi Antonelli staat bovenaan met 390 punten ([formula1.com](https://www.formula1.com/en/results))."
    pub_actions = PublicLookupActions(
        None,
        None,
        type("Auth", (), {"action_names": ("start_background_research",), "available_for": staticmethod(lambda _: True)})(),
    )
    pub_receipt = ConversationActionReceipt(
        ConversationActionCall(
            "p1",
            "search_public_info",
            {"question": "Stand Formule 1", "public_review": "public_unlinked", "answer_directly": True},
        ),
        {
            "status": "verified",
            "result": {
                "content": raw_content,
                "content_sha256": hashlib.sha256(raw_content.encode()).hexdigest(),
                "sources": [{"url": "https://www.formula1.com/en/results"}],
                "verification_scope": "research_artifact_only",
            },
        },
    )
    assert (
        pub_actions.direct_voice_reply(owner_turn, (pub_receipt,))
        == "Kimi Antonelli staat bovenaan met 390 punten."
    )

    # ConversationService executes ONLY 1 model call on sourced public lookup and omits SPEAK_AND_CONTINUE when allow_interim_speech=False
    identity = IdentityProfile("Eva", "Huisgenoot.", ("Eerlijk.",), 80)
    seen_available: list[tuple[str, ...]] = []
    model_calls = 0

    class OnePhaseModel:
        def generate(self, *args: Any, **kwargs: Any) -> ConversationModelResult:
            nonlocal model_calls
            model_calls += 1
            seen_available.append(tuple(kwargs.get("available_actions") or ()))
            return ConversationModelResult(
                None,
                "gpt-6-sol",
                ConversationActionCall(
                    "p1",
                    "search_public_info",
                    {"question": "Stand Formule 1", "public_review": "public_unlinked", "answer_directly": True},
                ),
            )

    class Router:
        action_names = ("search_public_info",)

        def pending(self, turn: ConversationTurn) -> None:
            return None

        def active_context(self, turn: ConversationTurn) -> tuple[str, ...]:
            return ()

        def execute(self, turn: ConversationTurn, call: ConversationActionCall) -> ConversationActionReceipt:
            return pub_receipt

        def direct_voice_reply(self, turn: ConversationTurn, receipts: tuple[ConversationActionReceipt, ...]) -> str | None:
            return pub_actions.direct_voice_reply(turn, receipts)

        def reply_guard(self, turn: ConversationTurn, receipts: tuple[ConversationActionReceipt, ...]):
            return pub_actions.reply_guard(turn, receipts)

    ctx = VoiceContext((), (), lambda _: None, lambda _: None, allow_interim_speech=False)
    with voice_context(ctx):
        reply = LivingConversation(_Memory(), OnePhaseModel(), identity, Router()).respond(owner_turn)

    assert model_calls == 1
    assert SPEAK_AND_CONTINUE not in seen_available[0]
    assert reply.text == "Kimi Antonelli staat bovenaan met 390 punten."


def test_user_stop_delegated_conflict_marks_cancelled_without_false_self_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from datetime import timedelta
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.adapters.postgres.delegated_work import DelegatedWorkConflict
    import eva.adapters.postgres.work_corrections as corrections
    from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
    import eva.bootstrap.delegated_digital_runner as runner_module
    from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
    from eva.contracts.canonical_json import canonical_sha256

    empty_actions = lambda *args: SimpleNamespace(action_names=(), available_for=lambda _t: False)
    monkeypatch.setattr(runner_module, "BackgroundWorkProgress", empty_actions)
    monkeypatch.setattr(runner_module, "ComponentImprovementActions", empty_actions)
    monkeypatch.setattr(runner_module, "load_work_progress", lambda *args: None)
    monkeypatch.setattr(corrections, "work_corrections", lambda *args: ())

    source = ConversationTurn.private(
        "tenant", "install", "owner", "chat", "message",
        "Onderzoek en stop direct.", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    root = Path(__file__).resolve().parents[3] / "src/eva"
    rel_path = "bootstrap/delegated_digital_runner.py"
    profile = DelegatedDigitalProfile(
        "model:test", "a" * 64, "b" * 64, ("use_connector_tool",),
        ((rel_path, hashlib.sha256((root / rel_path).read_bytes()).hexdigest()),),
    )
    spec = profile.build_spec(
        source={
            k: getattr(source, k)
            for k in ("tenant_id", "installation_id", "principal_id", "conversation_id", "message_id")
        } | {"audience": {"kind": "private_person", "principal_id": "owner"}},
        source_ingress_sha256=canonical_sha256(PostgresConversationJournal._ingress_data(source)),
        work_id="work:stop-race",
        episode_id="episode:stop-race",
        generation=1,
        parent_task_id="task:stop-race",
        owner_principal_id="owner",
        principal_binding_id="binding:one",
        task="Onderzoek en stop direct.",
        created_at=NOW,
        deadline=NOW + timedelta(seconds=300),
    )

    from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
    assert callable(getattr(PostgresDelegatedWorkStore, "stop_requested", None))

    class StoppedStore:
        _engine = None
        requested = True

        def authorize_tool_dispatch(self, _call: Any) -> None:
            raise DelegatedWorkConflict("research call is stopped or no longer authorized")

        def stop_requested(self, _call: Any) -> bool:
            return self.requested

    class Journal:
        def __init__(self) -> None:
            self.usages: list[ConversationModelUsage] = []

        def begin_model_request(self, _turn: Any) -> str:
            return str(len(self.usages))

        def complete_model_request(self, _turn: Any, _req: str, usage: ConversationModelUsage, **_kw: Any) -> None:
            self.usages.append(usage)

        def model_usage(self, _turn: Any) -> ConversationModelUsage:
            return ConversationModelUsage.aggregate(tuple(self.usages))

    class Tools:
        action_names = ("use_connector_tool",)

        def available_for(self, _turn: Any) -> bool:
            return True

        def active_context(self, _turn: Any) -> tuple[str, ...]:
            return ()

        def pending(self, _turn: Any, *, step_index: int) -> None:
            return None

        def execute(self, turn: Any, call: Any, *, step_index: int) -> ConversationActionReceipt:
            from eva.application.background_execution import authorize_background_dispatch
            authorize_background_dispatch(turn)
            return ConversationActionReceipt(call, {"status": "verified"})

    class OneToolCallModel:
        def generate(self, *_args: Any, **_kwargs: Any) -> ConversationModelResult:
            return ConversationModelResult(
                None,
                "controlled",
                ConversationActionCall("call-stop-1", "use_connector_tool", {}),
                usage=ConversationModelUsage.measured(tool_calls=1, input_tokens=30, output_tokens=10),
            )

    from test_conversation import _Memory
    observed_failures: list[Any] = []
    store = StoppedStore()
    runner = DelegatedDigitalRunner(
        store,
        profile,
        source_loader=lambda _: source,
        memory=_Memory(),
        model=OneToolCallModel(),
        identity=IdentityProfile("Eva", "Huisgenoot.", ("Eerlijk.",)),
        connector_tools=(Tools(),),
        journal_factory=lambda *_: Journal(),
        clock=lambda: NOW,
        failure_observer=lambda *a: observed_failures.append(a),
    )
    outcome = asyncio.run(runner.run(spec, call_id="child-call:1", cancellation_event=asyncio.Event()))
    assert outcome.status == "cancelled"
    assert observed_failures == []

    store.requested = False
    conflict_outcome = asyncio.run(runner.run(spec, call_id="child-call:2", cancellation_event=asyncio.Event()))
    assert conflict_outcome.status == "internal_error"
    assert observed_failures == []


def test_live_provider_zero_part_response_retries_once_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib import import_module
    from typing import AsyncIterator
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo, DeltaThinkingPart, DeltaToolCall, FunctionModel
    from pydantic_ai.models.wrapper import WrapperModel
    from eva.adapters.model.openai_codex_provider import RawUsageAttestation
    from eva.contracts.memory import MemoryRecall

    mod = import_module("eva.adapters.model.pydantic_conversation")

    class _AttestingModel(WrapperModel):
        def __init__(self, wrapped: FunctionModel, owner: Any) -> None:
            super().__init__(wrapped)
            self._owner = owner

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def request_stream(self, messages: Any, model_settings: Any, model_request_parameters: Any, run_context: Any = None) -> AsyncIterator[Any]:
            async with self.wrapped.request_stream(messages, model_settings, model_request_parameters, run_context) as streamed:
                try:
                    yield streamed
                finally:
                    u = streamed.usage
                    self._owner._last_usage = RawUsageAttestation(
                        u.input_tokens, u.output_tokens, u.input_tokens + u.output_tokens,
                    )

    class ZeroPartThenAnswerProvider:
        entered = 0

        def __init__(self, _settings: Any, *, credential_loader: Any) -> None:
            self._credential_loader = credential_loader
            self.access_token_sha256 = "0" * 64
            self.local_stream_closed = True
            self.observation = None
            self._last_usage = RawUsageAttestation(50, 4, 54)
            self.model = _AttestingModel(
                FunctionModel(
                    self._respond,
                    stream_function=self._stream,
                    model_name="gpt-6-sol",
                ),
                self,
            )

        async def __aenter__(self) -> ZeroPartThenAnswerProvider:
            type(self).entered += 1
            self._credential_loader()
            self._attempt = type(self).entered
            return self

        async def __aexit__(self, *_err: object) -> None:
            return None

        def consume_raw_usage(self) -> RawUsageAttestation:
            return self._last_usage

        async def _respond(self, _messages: Any, _info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart("In de woonkamer is het 21,5 graden.")])

        async def _stream(self, _messages: Any, _info: AgentInfo) -> AsyncIterator[str | dict[int, DeltaToolCall | DeltaThinkingPart]]:
            if self._attempt == 1:
                yield {0: DeltaThinkingPart(content="hmm")}
                return
            yield "In de woonkamer is het 21,5 graden."

    monkeypatch.setattr(mod, "OpenAICodexProvider", ZeroPartThenAnswerProvider)
    from eva.application.memory import PresenceMemory
    from eva.contracts.canonical_json import canonical_sha256
    recall = MemoryRecall(
        schema_version=1,
        contract="MemoryRecall/v1",
        recall_id="recall:zero-part",
        query_purpose="conversation_reply",
        tenant_id="tenant-home",
        principal_id="33333333-3333-4333-8333-333333333333",
        conversation_id="voice-1",
        project_id=None,
        requested_valid_at="2026-11-15T00:30:00Z",
        admitted_fact_ids_sha256=canonical_sha256([]),
        selected=[],
        excluded_reasons={},
        projection_version="providerless-test-v1",
        scope_sha256=canonical_sha256({"kind": "person"}),
        created_at="2026-11-15T00:30:00Z",
    )
    adapter = mod.PydanticConversationModel(auth_file=tmp_path / "unused.json")
    monkeypatch.setattr(adapter, "_load_auth", lambda: ("tok", "acct"))
    res = adapter.generate(
        _private_turn("Wat is de temperatuur?"),
        IdentityProfile("Eva", "Huisgenoot.", ("Eerlijk.",), 80),
        PresenceMemory(recall, ()),
        (),
    )
    assert ZeroPartThenAnswerProvider.entered == 2
    assert res.text == "In de woonkamer is het 21,5 graden."
    assert res.usage.model_attempts == 2
    assert res.usage.measurement == "partial"
    assert res.usage.input_tokens > 0
    assert res.usage.output_tokens > 0


def test_model_selected_home_observations_are_read_only_and_do_not_leak_locations(monkeypatch):
    owner = _private_turn("Toon de stand", principal_id="owner-jaap")
    other = _private_turn("Is er iemand thuis?", principal_id="family-other")
    settings = HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
        event_domains=("light", "person"), api_enabled=True,
    )
    fast = SmartHomeFastActions(settings)
    rows = [
        {"entity_id": "light.desk", "state": "on", "attributes": {"friendly_name": "Bureau"}},
        {"entity_id": "light.hall", "state": "off"},
        {"entity_id": "light.stairs", "state": "unavailable"},
        {"entity_id": "switch.unrelated", "state": "on"},
        {"entity_id": "person.one", "state": "home", "attributes": {"latitude": 51.123}},
        {"entity_id": "person.two", "state": "unavailable"},
        {"entity_id": "person.three", "state": "private-location"},
        {"entity_id": "weather.local", "state": "cloudy",
         "attributes": {"temperature": 51.5, "temperature_unit": "°F"}},
    ]
    calls = []

    def get_states(method, path, payload=None):
        calls.append((method, path))
        assert payload is None
        return rows

    monkeypatch.setattr(fast, "_ha_request", get_states)
    lights = fast.execute(owner, ConversationActionCall("lights", SMART_HOME_LIVE.name,
        {"operation": "read_status", "domain": "light", "state": "on"})).output
    assert lights["status"] == "partial"
    assert lights["completeness"] == "partial"
    assert lights["matching_state_count"] == 1
    assert lights["unknown_count"] == 1
    light_entities = lights["entities"]
    assert isinstance(light_entities, list)
    assert [r.get("entity_id") for r in light_entities if isinstance(r, dict)] == ["light.desk"]
    weather = fast.execute(owner, ConversationActionCall("weather", SMART_HOME_LIVE.name,
        {"operation": "read_status", "domain": "weather"})).output
    weather_entities = weather["entities"]
    assert isinstance(weather_entities, list) and len(weather_entities) == 1
    weather_entity = weather_entities[0]
    assert isinstance(weather_entity, dict) and weather_entity.get("temperature_unit") == "°F"
    assert "temperature_c" not in weather_entity
    with pytest.raises(ConversationConflict):
        fast.execute(other, ConversationActionCall("deny-presence", SMART_HOME_LIVE.name,
            {"operation": "read_presence"}))
    assert calls == [("GET", "/api/states")] * 2
    presence = fast.execute(owner, ConversationActionCall("presence", SMART_HOME_LIVE.name,
        {"operation": "read_presence"})).output
    assert presence["home_indications"] == 1
    assert presence["unknown_indications"] == 1
    assert "private-location" not in json.dumps(presence)
    assert "latitude" not in json.dumps(presence)
    assert calls == [("GET", "/api/states")] * 3

    rows[:] = [{"entity_id": "person.one", "state": "unavailable"}]
    presence = fast.execute(owner, ConversationActionCall("unknown-presence", SMART_HOME_LIVE.name,
        {"operation": "read_presence"})).output
    assert presence["status"] == "unavailable"
    assert presence["unknown_indications"] == 1


def test_family_calendar_is_only_the_explicitly_configured_source(monkeypatch):
    owner = _private_turn("Wat staat er als volgende op de gezinsagenda?", principal_id="owner-jaap")
    other = _private_turn("Wat staat er op de gezinsagenda?", principal_id="not-allowed")
    fast = SmartHomeFastActions(HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
        event_domains=("light",), api_enabled=True,
    ))
    calls = []

    def fixture_http(url, token, method, path, **kwargs):
        calls.append((method, path))
        assert method == "GET"
        assert path.startswith("/api/calendars/calendar.shared?")
        return 200, {}, b"[]"

    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", fixture_http)
    monkeypatch.delenv("EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY", raising=False)
    call = ConversationActionCall("calendar", SMART_HOME_LIVE.name, {"operation": "read_family_calendar"})
    assert fast.execute(owner, call).output["reason"] == "family_calendar_not_configured"
    assert not calls
    monkeypatch.setenv("EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY", "calendar.shared")
    with pytest.raises(ConversationConflict):
        fast.execute(other, call)
    assert not calls
    assert fast.execute(owner, call).output["status"] == "verified"
    assert len(calls) == 1

@pytest.mark.parametrize("op,first,last,summarize", [
    ({"operation": "read_climate", "target": "woonkamer"},
     {"entity_id": "climate.woonkamer", "state": "heat", "attributes": {"current_temperature": 21.5}},
     {"entity_id": "climate.woonkamer", "state": "heat", "attributes": {"current_temperature": 19.5}},
     lambda r: str(r["climate_zones"][0]["current_temperature_c"])),
    ({"operation": "read_status", "domain": "light"},
     {"entity_id": "light.lamp", "state": "on"},
     {"entity_id": "light.lamp", "state": "off"},
     lambda r: str(r["entities"][0]["state"])),
    ({"operation": "read_status", "domain": "weather"},
     {"entity_id": "weather.thuis", "state": "sunny"},
     {"entity_id": "weather.thuis", "state": "rainy"},
     lambda r: str(r["entities"][0]["state"])),
    ({"operation": "read_presence"},
     {"entity_id": "person.fixture", "state": "home"},
     {"entity_id": "person.fixture", "state": "away"},
     lambda r: str(r["home_indications"])),
])
def test_repeated_current_query_reads_live_source_and_history_is_distinct(
    monkeypatch, op, first, last, summarize,
):
    from dataclasses import replace
    from eva.application.conversation import RecentConversationMessage
    from tests.application.test_conversation import _Memory

    snapshot: list[Any] = [first]
    fetched: list[Any] = []

    def fixture_http(_origin, _token, method, path, **_kwargs):
        assert (method, path) == ("GET", "/api/states")
        fetched.append(snapshot[0])
        if snapshot[0] is None:
            raise TimeoutError("synthetic outage")
        return 200, {}, json.dumps(snapshot).encode()
    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", fixture_http)
    fast = SmartHomeFastActions(HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
        event_domains=("light",), api_enabled=True,
    ))
    results = []

    class Actions:
        action_names = (SMART_HOME_LIVE.name,)
        contact_reply_allowed = staticmethod(fast.contact_reply_allowed)

        def pending(self, turn: ConversationTurn) -> None:
            return None

        def active_context(self, turn: ConversationTurn) -> tuple[str, ...]:
            return ()

        def available_action_names(self, turn: ConversationTurn) -> tuple[str, ...]:
            return self.action_names

        def memory_query_hints(self, turn: ConversationTurn) -> tuple[str, ...]:
            return ()

        def execute(self, turn: ConversationTurn, call: ConversationActionCall) -> ConversationActionReceipt:
            receipt = fast.execute(turn, call)
            results.append(receipt)
            return receipt

    class ScriptedTestModel:
        def generate(self, turn, identity, memory, recent_messages=(), **context: Any):
            instructions = " ".join(context["self_context"])
            assert "even if the same question was just answered" in instructions
            assert "never report an earlier value as the current one" in instructions
            if turn.message_id == "history":
                assert recent_messages[0].text == f"Actueel: {summarize(results[0].output)}."
                return ConversationModelResult(f"Eerder: {summarize(results[0].output)}.", "fixture")
            completed = context["completed_action"]
            if completed is None:
                assert SMART_HOME_LIVE.name in context["available_actions"]
                return ConversationModelResult(None, "fixture",
                    ConversationActionCall("read-" + turn.message_id, SMART_HOME_LIVE.name, op))
            output = completed.output
            reply = f"Actueel: {summarize(output)}." if output["status"] == "verified" else "Bron onbereikbaar."
            return ConversationModelResult(reply, "fixture")

    conv = LivingConversation(_Memory(), ScriptedTestModel(), IdentityProfile("Eva", "Huisgenoot.", ("Eerlijk.",), 80), Actions())
    question = _private_turn("Hoe staat het er op dit moment mee?")
    reply1 = conv.respond(replace(question, message_id="first")).text
    recent = (RecentConversationMessage("Eva", reply1, question.occurred_at),)
    snapshot[0] = last
    reply2 = conv.respond(replace(question, message_id="second"), recent).text
    assert reply1 != reply2
    assert fetched == [first, last]
    assert [r.output["status"] for r in results] == ["verified", "verified"]
    assert reply2 == f"Actueel: {summarize(results[1].output)}."
    history = replace(question, message_id="history", text="Wat zei je daarnet?")
    assert conv.respond(history, recent).text == f"Eerder: {summarize(results[0].output)}."
    assert fetched == [first, last]
    snapshot[0] = None
    assert conv.respond(replace(question, message_id="outage"), recent).text == "Bron onbereikbaar."
    assert fetched == [first, last, None]
    assert results[-1].output["status"] != "verified"


@pytest.mark.parametrize("available", [True, False])
def test_foreground_timing_distinguishes_slow_source_from_model_without_content(monkeypatch, available):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from time import sleep

    from eva.application import conversation as protocol
    from tests.application.test_contact_model import Model
    from tests.application.test_conversation import _Memory

    records = []
    requests = []
    # This fixture measures two model phases. The deployment's learned-control
    # shortcut deliberately returns the first verified reading without phase two.
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    question = _private_turn("Wat is de temperatuur in de proefruimte?")
    model_receipts = []
    secret = "sensitive-fixture-not-for-journal"

    class Source(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            requests.append(self.path)
            assert self.path == "/api/states"
            sleep(0.18)
            raw = json.dumps([{
                "entity_id": "climate.proefruimte", "state": "heat",
                "attributes": {"current_temperature": 21.5, "access_token": secret},
            }]).encode()
            self.send_response(200 if available else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    monkeypatch.setattr(protocol._INITIAL_MEMORY_TIMING_LOG, "info",
        lambda label, body: records.append((label, json.loads(body))))
    with ThreadingHTTPServer(("127.0.0.1", 0), Source) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            settings = HomeAssistantProviderSettings(
                endpoint_url=f"http://127.0.0.1:{server.server_port}",
                credential=secret,
                effects_enabled=False, effect_allowlist=(),
                effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
                event_domains=("light",), api_enabled=True,
            )

            class Actions(SmartHomeFastActions):
                def available_action_names(self, turn: ConversationTurn) -> tuple[str, ...]:
                    return self.action_names if self.available_for(turn) else ()

                def memory_query_hints(self, turn: ConversationTurn) -> tuple[str, ...]:
                    return ()

            actions = Actions(settings)

            def model_output(_turn, context):
                receipt = context["completed_action"]
                if receipt is None:
                    return ConversationActionCall("query", SMART_HOME_LIVE.name,
                        {"operation": "read_climate", "target": "proefruimte"})
                model_receipts.append(receipt.output["status"])
                return "Het is 21,5 graden." if receipt.output["status"] == "verified" else "Bron onbereikbaar."

            assistant = LivingConversation(_Memory(), Model(model_output),
                IdentityProfile("Eva", "Huisgenoot.", ("Eerlijk.",), 80), actions)
            result = assistant.respond(question)
        finally:
            server.shutdown()
            thread.join(5)

    assert requests == ["/api/states"]
    assert result.text == ("Het is 21,5 graden." if available else "Bron onbereikbaar.")
    phases = [body for label, body in records if label.startswith("conversation_model_phase_timing ")]
    tools = [body for label, body in records if label.startswith("conversation_action_completion ")]
    assert [phase["phase_index"] for phase in phases] == [0, 1]
    assert len(tools) == 1 and tools[0]["status"] == model_receipts[0]
    assert tools[0]["phase_index"] == 0
    assert tools[0]["elapsed_ms"] >= 170
    assert all(phase["elapsed_ms"] < tools[0]["elapsed_ms"] for phase in phases)
    assert {body["message_id_sha256"] for body in [*phases, *tools]} == {
        hashlib.sha256(question.message_id.encode()).hexdigest()}
    emitted = json.dumps(records)
    assert all(value not in emitted for value in (secret, question.text, "climate.proefruimte", "21.5"))


def test_read_calendars_merges_owner_calendars_and_blocks_shared_room(monkeypatch) -> None:
    from dataclasses import replace

    fast = SmartHomeFastActions(HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
        event_domains=("light",), api_enabled=True,
    ))
    owner = replace(_private_turn("Wat staat er morgen op de agenda?", principal_id="owner-jaap"), occurred_at="2026-12-08T21:00:00Z")
    shared_room = SimpleNamespace(
        conversation_id="household:h1:conversation:1",
        principal_id="owner-jaap",
        occurred_at="2026-12-08T21:00:00Z",
        audience=SimpleNamespace(kind="household", principal_id="owner-jaap"),
    )
    tg_group = SimpleNamespace(
        conversation_id="tg:group:1",
        principal_id="owner-jaap",
        occurred_at="2026-12-08T21:00:00Z",
        audience=SimpleNamespace(kind="telegram_group", principal_id="owner-jaap"),
    )
    guest = replace(_private_turn("Wat staat er morgen op de agenda?", principal_id="guest-visitor"), occurred_at="2026-12-08T21:00:00Z")

    def fixture_http(_origin, _token, method, path, **_kwargs):
        assert method == "GET"
        if path == "/api/calendars":
            return 200, {}, json.dumps([
                {"entity_id": "calendar.shared", "name": "Gezin"},
                {"entity_id": "calendar.owner_main", "name": "Eigenaar"},
                {"entity_id": "calendar.broken", "name": "Stuk"},
            ]).encode()
        if path.startswith("/api/calendars/calendar.shared?"):
            return 200, {}, json.dumps([
                {"summary": "Gezinsdiner", "start": {"dateTime": "2026-12-09T18:00:00+01:00"}, "end": {"dateTime": "2026-12-09T19:00:00+01:00"}},
            ]).encode()
        if path.startswith("/api/calendars/calendar.owner_main?"):
            return 200, {}, json.dumps([
                {"summary": "Tandarts", "start": {"dateTime": "2026-12-09T09:30:00+01:00"}, "end": {"dateTime": "2026-12-09T10:00:00+01:00"}},
            ]).encode()
        if path.startswith("/api/calendars/calendar.broken?"):
            return 500, {}, b"err"
        raise AssertionError(f"Unexpected HA path: {path}")

    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", fixture_http)
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")

    call = ConversationActionCall("cals", SMART_HOME_LIVE.name, {"operation": "read_calendars", "calendar_date": "2026-12-09"})
    assert fast.available_for(shared_room) is True
    with pytest.raises(ConversationConflict):
        fast.execute(shared_room, call)
    assert fast.available_for(tg_group) is False
    with pytest.raises(ConversationConflict):
        fast.execute(tg_group, call)
    with pytest.raises(ConversationConflict):
        fast.execute(guest, call)

    receipt = fast.execute(owner, call)
    assert receipt.output["status"] == "partial"
    assert receipt.output["completeness"] == "partial"
    assert receipt.output["ok"] is False
    assert receipt.output["calendars_checked"] == ["Gezin", "Eigenaar"]
    assert receipt.output["sources_checked"] == ["Gezin", "Eigenaar"]
    assert receipt.output["sources_unavailable"] == ["Stuk"]
    assert fast.can_continue_after(owner, receipt) is True
    assert fast.contact_reply_allowed(owner, receipt) is True
    events = receipt.output["events"]
    assert isinstance(events, list)
    assert [ev["summary"] for ev in events if isinstance(ev, dict)] == ["Tandarts", "Gezinsdiner"]
    assert [ev["calendar"] for ev in events if isinstance(ev, dict)] == ["Eigenaar", "Gezin"]
    assert "calendar." not in json.dumps(receipt.output)

    filtered = fast.execute(
        owner,
        ConversationActionCall("cals-t", SMART_HOME_LIVE.name, {"operation": "read_calendars", "calendar_date": "2026-12-09", "target": "eigenaar"}),
    )
    assert filtered.output["status"] == "verified"
    assert filtered.output["completeness"] == "complete"
    assert filtered.output["ok"] is True
    assert filtered.output["calendars_checked"] == ["Eigenaar"]
    assert filtered.output["sources_unavailable"] == []
    f_events = filtered.output["events"]
    assert isinstance(f_events, list)
    assert [ev["summary"] for ev in f_events if isinstance(ev, dict)] == ["Tandarts"]


def test_multi_source_completeness_never_marks_partial_or_empty_with_missing_source_as_complete(monkeypatch) -> None:
    from dataclasses import replace

    fast = SmartHomeFastActions(HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
        event_domains=("light", "climate", "sensor", "person"), api_enabled=True,
    ))
    owner = replace(_private_turn("Controleer bronnen", principal_id="owner-jaap"), occurred_at="2026-12-08T21:00:00Z")

    # 1. Calendar: one empty + one unreachable -> partial (NEVER verified!), lists missing source
    def cal_http(_origin, _token, method, path, **_kwargs):
        assert method == "GET"
        if path == "/api/calendars":
            return 200, {}, json.dumps([
                {"entity_id": "calendar.empty_one", "name": "Gezin"},
                {"entity_id": "calendar.down_one", "name": "Werk"},
            ]).encode()
        if path.startswith("/api/calendars/calendar.empty_one?"):
            return 200, {}, b"[]"
        if path.startswith("/api/calendars/calendar.down_one?"):
            return 503, {}, b"down"
        raise AssertionError(f"Unexpected HA path: {path}")

    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", cal_http)
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    cal_rec = fast.execute(owner, ConversationActionCall("c-part", SMART_HOME_LIVE.name, {
        "operation": "read_calendars", "calendar_date": "2026-12-09",
    }))
    assert cal_rec.output["status"] == "partial"
    assert cal_rec.output["completeness"] == "partial"
    assert cal_rec.output["events"] == []
    assert cal_rec.output["sources_checked"] == ["Gezin"]
    assert cal_rec.output["sources_unavailable"] == ["Werk"]

    # 2. All calendars unreachable or zero calendars configured -> unavailable (never verified!)
    def cal_all_down(_origin, _token, method, path, **_kwargs):
        if path == "/api/calendars":
            return 200, {}, json.dumps([{"entity_id": "calendar.down_one", "name": "calendar.down_one"}]).encode()
        return 503, {}, b"down"

    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", cal_all_down)
    cal_down = fast.execute(owner, ConversationActionCall("c-down", SMART_HOME_LIVE.name, {
        "operation": "read_calendars", "calendar_date": "2026-12-09",
    }))
    assert cal_down.output["status"] == "unavailable"
    assert cal_down.output["completeness"] == "unavailable"
    assert cal_down.output["sources_unavailable"] == ["down one"]
    assert "calendar." not in json.dumps(cal_down.output)

    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", lambda *_a, **_kw: (200, {}, b"[]"))
    cal_none = fast.execute(owner, ConversationActionCall("c-none", SMART_HOME_LIVE.name, {
        "operation": "read_calendars", "calendar_date": "2026-12-09",
    }))
    assert cal_none.output["status"] == "unavailable"
    assert cal_none.output["completeness"] == "unavailable"
    assert cal_none.output["ok"] is False

    # 2b. read_family_calendar completeness + sanitized source lists
    monkeypatch.setenv("EVA_HOME_ASSISTANT_FAMILY_CALENDAR_ENTITY", "calendar.gezin_shared")
    fam_ok = fast.execute(owner, ConversationActionCall("f-ok", SMART_HOME_LIVE.name, {"operation": "read_family_calendar"})).output
    assert fam_ok["status"] == "verified"
    assert fam_ok["completeness"] == "complete"
    assert fam_ok["sources_checked"] == ["gezin shared"]
    assert fam_ok["sources_unavailable"] == []
    monkeypatch.setattr("eva.providers.smart_home_fast_actions.ha_http_request", lambda *_a, **_kw: (503, {}, b"err"))
    fam_down = fast.execute(owner, ConversationActionCall("f-down", SMART_HOME_LIVE.name, {"operation": "read_family_calendar"})).output
    assert fam_down["status"] == "unavailable"
    assert fam_down["completeness"] == "unavailable"
    assert fam_down["sources_checked"] == []
    assert fam_down["sources_unavailable"] == ["gezin shared"]

    # 3. Climate (named target + broad overview), status, and presence across mixed healthy + unavailable HA entities
    mixed_states = [
        {"entity_id": "climate.woonkamer", "state": "heat", "attributes": {"friendly_name": "Woonkamer", "current_temperature": 20.5}},
        {"entity_id": "climate.slaapkamer", "state": "unavailable", "attributes": {"friendly_name": "climate.slaapkamer"}},
        {"entity_id": "sensor.woonkamer_temp", "state": "unavailable", "attributes": {"friendly_name": "Woonkamer sensor", "device_class": "temperature", "unit_of_measurement": "°C"}},
        {"entity_id": "light.bureau", "state": "off", "attributes": {"friendly_name": "Bureaulamp"}},
        {"entity_id": "light.hal_lamp", "state": "unavailable", "attributes": {"friendly_name": "light.hal_lamp"}},
        {"entity_id": "person.one", "state": "home"},
        {"entity_id": "person.two", "state": "unavailable"},
    ]
    monkeypatch.setattr(fast, "_ha_request", lambda method, path, payload=None: mixed_states)

    clim = fast.execute(owner, ConversationActionCall("cl-part", SMART_HOME_LIVE.name, {"operation": "read_climate", "target": "woonkamer"})).output
    assert clim["status"] == "partial"
    assert clim["completeness"] == "partial"
    assert clim["sources_checked"] == ["Woonkamer"]
    assert clim["sources_unavailable"] == ["Woonkamer sensor"]
    assert "sensor.woonkamer_temp" not in json.dumps(clim["sources_unavailable"])

    # The intentionally broad overview still shows mixed availability.
    overview = fast.execute(owner, ConversationActionCall("cl-overview", SMART_HOME_LIVE.name, {"operation": "read_climate"})).output
    assert overview["status"] == "partial"
    assert overview["completeness"] == "partial"
    assert overview["sources_checked"] == ["Woonkamer"]
    assert overview["sources_unavailable"] == ["slaapkamer", "Woonkamer sensor"]
    assert "climate.slaapkamer" not in json.dumps(overview["sources_unavailable"])

    st = fast.execute(owner, ConversationActionCall("st-part", SMART_HOME_LIVE.name, {"operation": "read_status", "domain": "light", "state": "on"})).output
    assert st["status"] == "partial"
    assert st["completeness"] == "partial"
    assert st["matching_state_count"] == 0
    assert st["unknown_count"] == 1
    assert st["sources_checked"] == ["Bureaulamp"]
    assert st["sources_unavailable"] == ["hal lamp"]
    assert "light.hal_lamp" not in json.dumps(st["sources_unavailable"])

    pres = fast.execute(owner, ConversationActionCall("pr-part", SMART_HOME_LIVE.name, {"operation": "read_presence"})).output
    assert pres["status"] == "partial"
    assert pres["completeness"] == "partial"
    assert pres["home_indications"] == 1
    assert pres["unknown_indications"] == 1
    assert "person." not in json.dumps(pres)


def test_named_home_source_never_broadens_and_overview_discloses_coverage(monkeypatch) -> None:
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import urlsplit

    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    inventory = [
        {"entity_id": "calendar.work", "name": "Werkrooster"},
        {"entity_id": "calendar.empty", "name": "Feestdagen"},
        {"entity_id": "calendar.down", "name": "Sportclub"},
        {"entity_id": "calendar.local", "name": "Vrijwilligers Werkrooster"},
    ]
    rows = [
        {"entity_id": "climate.keuken", "state": "heat",
         "attributes": {"friendly_name": "Keuken", "current_temperature": 21.125}},
        {"entity_id": "climate.zolder", "state": "unavailable", "attributes": {"friendly_name": "Zolder"}},
        {"entity_id": "weather.local", "state": "cloudy", "attributes": {"temperature": 8}},
    ]
    marker = "UITSLUITEND-WERKROOSTER"
    event = {"summary": marker, "start": {"dateTime": "2026-12-09T09:00:00+01:00"},
             "end": {"dateTime": "2026-12-09T09:30:00+01:00"}}
    paths: list[str] = []

    class HomeAssistantFixture(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            paths.append(path)
            body: object
            status = 200
            if path == "/api/calendars":
                body = inventory
            elif path == "/api/states":
                body = rows
            elif path.endswith("/calendar.work"):
                body = [event]
            elif path.endswith("/calendar.down"):
                status, body = 503, {}
            else:
                body = []
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), HomeAssistantFixture) as server:
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            fast = SmartHomeFastActions(HomeAssistantProviderSettings(
                endpoint_url=f"http://127.0.0.1:{server.server_port}", credential="fixture",
                effects_enabled=False, effect_allowlist=(),
                effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
                event_domains=(), api_enabled=True,
            ))
            owner = replace(_private_turn("Controleer de bron"), occurred_at="2026-12-08T21:00:00Z")

            def read(op: str, target: str | None = None) -> ConversationActionReceipt:
                paths.clear()
                args: dict[str, JsonValue] = {"operation": op}
                if op == "read_calendars":
                    args["calendar_date"] = "2026-12-09"
                if target is not None:
                    args["target"] = target
                return fast.execute(owner, ConversationActionCall("scope", SMART_HOME_LIVE.name, args))

            for target in ("Studieverlof", "Werkrooster archief"):
                missing = read("read_calendars", target)
                assert missing.output["status"] == "target_not_found"
                assert missing.output["events"] == []
                assert paths == ["/api/calendars"]
                assert fast.can_continue_after(owner, missing)
                assert not fast.contact_reply_allowed(owner, missing)

            for target in ("Werkrooster", "calendar.work"):
                matched = read("read_calendars", target)
                assert matched.output["status"] == "verified"
                assert marker in json.dumps(matched.output)
                assert paths == ["/api/calendars", "/api/calendars/calendar.work"]

            inventory[0]["name"] = "Privé Werkrooster"
            ambiguous = read("read_calendars", "Werkrooster")
            assert ambiguous.output["reason"] == "ambiguous_target"
            assert paths == ["/api/calendars"]

            empty = read("read_calendars", "Feestdagen").output
            assert empty["status"] == "verified" and empty["events"] == []
            assert read("read_calendars", "Sportclub").output["status"] == "unavailable"
            broad = read("read_calendars", "alles").output
            assert broad["status"] == "partial" and marker in json.dumps(broad)

            for target in ("Serre", "Weerstation serre"):
                missing_room = read("read_climate", target).output
                assert missing_room["status"] == "target_not_found"
                assert missing_room["climate_zones"] == [] and missing_room["outdoor_weather"] == []
                assert paths == ["/api/states"]
            assert "21.125" in json.dumps(read("read_climate", "Keuken").output)
            assert read("read_climate", "Zolder").output["status"] == "unavailable"
            assert read("read_climate", "buiten").output["climate_zones"] == []
            assert read("read_climate", "buiten").output["outdoor_weather"]
            overview = read("read_climate").output
            assert overview["status"] == "partial" and "21.125" in json.dumps(overview)

            inventory[:] = [{"entity_id": f"calendar.test{i}", "name": f"Test {i}"} for i in range(13)]
            limited = read("read_calendars").output
            assert limited["status"] == "partial"
            assert limited["sources_not_checked_count"] == 1
            assert limited["sources_unavailable"] == []
            assert limited["truncated"] is False  # Event pagination and source coverage are distinct.
            assert len(paths) == 13  # Inventory + at most 12 event reads.
            assert "/api/calendars/calendar.test12" not in paths
            assert read("read_calendars", "Test 12").output["status"] == "verified"
            assert paths == ["/api/calendars", "/api/calendars/calendar.test12"]
        finally:
            server.shutdown()
            server_thread.join()
