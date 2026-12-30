"""Onboarding projections, speaker validation and short-turn performance."""

from types import SimpleNamespace

import pytest

from eva.application.task_runtime import engine
from eva.operations.appliance_setup import ApplianceSetupService


def test_voice_calculation_skips_identity_and_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    service = object.__new__(ApplianceSetupService)
    monkeypatch.setattr(service, "_record_active_voice_client", lambda *_: None)
    monkeypatch.setattr(service, "_load_state", lambda: {"profile": {"owner_name": "Ann"}})
    monkeypatch.setattr(service, "_load_character", lambda: pytest.fail("unnecessary identity load"))
    monkeypatch.setattr(service, "living_stage_snapshot", lambda **kw: pytest.fail("unnecessary dashboard"))
    monkeypatch.setattr(service, "record_stage_activity", lambda: None)
    fast = SimpleNamespace(try_fast_conversational_turn=lambda *a, **k: {"reply_text": "4"})
    monkeypatch.setattr(service, "_fastpath", fast, raising=False)
    result = service._handle_living_turn_inner({"text": "2+2", "_voice_fast_only": True})
    assert result["reply_text"] == "4"


def test_early_turn_excludes_guests_and_commands_and_counts_only_current_text() -> None:
    quick = engine().install_early_turn
    profile = {"owner_name": "Ann"}
    assert quick(None, profile, True, "2+2") is None
    assert quick(None, profile, False, "/kluis") is None
    assert quick(None, profile, False, "é" * 281) is None
    assert quick(None, profile, False, "2+2\n[Eerder in dit lopende spraakgesprek:" + "x" * 400) == ("Ann", "")


def test_speaker_hint_uses_registered_name() -> None:
    members = [{"role": "gezinshoofd", "member_id": "id", "display_name": "Ann", "voice_enrolled": True}]
    hint = {"member_id": "id", "status": "household_voice_candidate", "display_name": "Other", "similarity_pct": 200}
    owner, enrolled, match = engine().install_speaker(members, hint)
    assert owner == "id" and enrolled
    assert match == {**hint, "display_name": "Ann", "similarity_pct": 100}
    assert engine().install_speaker([], hint)[2] is None


def test_intro_retains_personalization_and_merges_names() -> None:
    state = {"profile": {"owner_name": "Ann", "family_members": ["Jim"]}, "hardware": {"tier": "small"}}
    intro = {"family_members": ["jim", "ann", "Tom", "Tom"], "eva_name": "Eef"}
    current = {"display_name": "Eva", "persona_note": "Kort"}
    data, updated, record = engine().install_intro(state, current, intro, "intro")
    assert data["family_members"] == ["Jim", "Tom"]
    assert current["display_name"] == "Eva"
    assert updated["display_name"] == "Eef" and updated["persona_note"] == "Kort"
    assert record["undoable"]
    _, change, _ = engine().install_preference(
        {"custom_rules": "Wees stil"}, {"kind": "household_rule", "rule_text": "WEES STIL"}
    )
    assert change["custom_rules"] == "Wees stil"


def test_provider_mode_avoids_invalid_or_repeated_switches() -> None:
    provider = engine().install_provider_mode
    model = {"mode": "api", "selected_api_id": "id"}
    current = {"selected_id": "id", "connections": {"id": {}}}
    assert provider(model, {}, {})[:2] == (False, None)
    assert provider(model, current, {})[:2] == (False, None)
    assert provider(model, {"connections": {"id": {}}}, {})[:2] == (True, "id")
    assert provider({}, current, {"selected_provider": "gemini_argon"}) == (True, None, "codex", "openai_codex")


def test_vault_keeps_secret_out_of_reply() -> None:
    native = engine()
    pending = {"service_id": "mail", "default_url": "https://example.invalid", "auth_mode": "imap_password"}
    config = native.install_vault_service(pending, "mail", "user:secret:extra", False)
    assert config["username"] == "user" and config["secret"] == "secret:extra"
    assert not config["run_probe"]
    assert native.install_vault_service(pending, "other", "x", False) is None
    assert "secret:extra" not in repr(native.install_vault_reply("mail", True))


def test_full_dialogue_builds_dashboard_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    service = object.__new__(ApplianceSetupService)
    household = {"owner_name": "Ann", "members": [], "family_members": [], "guest_mode_active": False}
    contexts: list[str] = []

    def snapshot(*, base_origin: str | None = None, _turn_context: str = "") -> dict[str, object]:
        contexts.append(_turn_context)
        if _turn_context == "speaker":
            return {"household": household}
        if _turn_context == "reply":
            return {"household": household, "eva": {"display_name": "Eva"}, "core_ready": False, "ai_ready": False}
        return {"contract": "EvaLivingStage/v1"}

    monkeypatch.setattr(service, "_record_active_voice_client", lambda *_: None)
    monkeypatch.setattr(service, "_load_state", lambda: {"profile": household})
    monkeypatch.setattr(service, "_load_character", lambda: {"display_name": "Eva"})
    monkeypatch.setattr(service, "_save_state", lambda *_: None)
    monkeypatch.setattr(service, "living_stage_snapshot", snapshot)
    monkeypatch.setattr(service, "_integration_hub", lambda: SimpleNamespace(get_pending_connection=lambda: None))
    fast = SimpleNamespace(try_fast_conversational_turn=lambda *a, **k: None)
    monkeypatch.setattr(service, "_fastpath", fast, raising=False)
    result = service._handle_living_turn_inner({"text": "Waar is de maan?"})
    assert result["stage"] == {"contract": "EvaLivingStage/v1"}
    assert contexts == ["speaker", "reply", ""]
