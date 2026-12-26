"""Use the actual guest switch and stored preferences without dispatching a request."""
from pathlib import Path

import pytest

from eva.adapters.model.pydantic_conversation import _live_eva_profile_instructions
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir


@pytest.mark.parametrize("isolated", [False, True])
def test_guest_switch_hides_preferences_across_reopen_and_restores_owner_tone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated: bool,
) -> None:
    root = tmp_path / "runtime"
    if isolated:
        monkeypatch.setenv("EVA_DATA_DIR", str(root))
        workspace = root / "wizard"
    else:
        monkeypatch.delenv("EVA_DATA_DIR", raising=False)
        workspace = tmp_path / "eva2-appliance"

    def reopen() -> ApplianceSetupService:
        return ApplianceSetupService(
            workspace=workspace, runtime_root=root, repo_root=Path(__file__).resolve().parents[3],
            codex_auth_file=tmp_path / "auth.json", dry_run_apply=True, http_get_json=lambda _u: (0, None),
        )

    wizard = reopen()
    mp = wizard._model_providers_dir()
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(mp))
    note, rule = "Gebruik privévoorbeeld Koraal.", "Houd rekening met de vioolles."
    wizard.save_character({
        "preset_id": "warm_huisgenoot", "persona_note": note, "custom_rules": rule,
        "personality_axes": {"opinion": "eigenwijs_eerlijk", "humour_style": "droog_gevat"},
    })
    wizard.handle_living_turn({"text": "Eva, antwoord voortaan bondiger."})
    wizard = reopen()
    scenes = ("opinion", "listen", "initiative", "news", "result")
    owner = {scene: _live_eva_profile_instructions(scene=scene) for scene in scenes}
    assert all(note in text and rule in text and "bondig" in text for text in owner.values())
    assert "zou ik hem niet afzeggen" in owner["opinion"]
    assert "Ik luister" in owner["listen"] and "koffie" not in owner["listen"]
    assert "Ik luister" not in owner["news"] and "koffie" not in owner["result"]
    wizard.set_guest_mode(enabled=True)
    guest = reopen()
    assert guest._load_state()["guest_mode_active"] is True
    assert is_guest_mode_active_in_mp_dir(mp)
    for scene in scenes:
        text = _live_eva_profile_instructions(scene=scene)
        assert "gast-/visitegrens" in text and note not in text and rule not in text and "bondig" not in text
    guest.set_guest_mode(enabled=False)
    assert not is_guest_mode_active_in_mp_dir(mp)
    assert owner == {scene: _live_eva_profile_instructions(scene=scene) for scene in scenes}


def test_privacy_sources_remain_independent_and_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "runtime"
    monkeypatch.setenv("EVA_DATA_DIR", str(root))
    mp = root / "work" / "model-providers"
    mp.mkdir(parents=True)
    other = tmp_path / "eva2-appliance" / "appliance-state.json"
    other.parent.mkdir()
    other.write_text('{"guest_mode_active":true}', encoding="utf-8")
    assert not is_guest_mode_active_in_mp_dir(mp)
    state = root / "wizard" / "appliance-state.json"
    state.parent.mkdir()
    state.write_text("invalid", encoding="utf-8")
    assert is_guest_mode_active_in_mp_dir(mp)
    state.write_text('{"guest_mode_active":false}', encoding="utf-8")
    assert not is_guest_mode_active_in_mp_dir(mp)
    head = mp / "household-head-state.json"
    for flag in ('{"guest_shield":{"manual_enabled":true}}', '{"guest_mode_active":true}'):
        head.write_text(flag, encoding="utf-8")
        assert is_guest_mode_active_in_mp_dir(mp)
