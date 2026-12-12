"""Profile persistence and tone examples for ordinary social contact."""

import json
from pathlib import Path

import pytest

from eva.adapters.model.pydantic_conversation import _live_eva_profile_instructions
from eva.application.character_examples import character_examples
from eva.operations.appliance_setup import ApplianceSetupService


@pytest.mark.parametrize("axis,alternate,index", [
    ("humour_style", "droog_gevat", 0),
    ("energy", "rustig", 0),
    ("brevity", "kort_krachtig", 1),
    ("opinion", "eigenwijs_eerlijk", 2),
])
def test_examples_reflect_the_selected_axis(axis: str, alternate: str, index: int) -> None:
    base = character_examples({})
    changed = character_examples({axis: alternate})
    assert [i for i in range(3) if base[i] != changed[i]] == [index]
    assert all(len(item["scene"]) <= 40 and len(item["eva"]) <= 160 for item in changed)


def test_save_reload_and_undo_preserve_personal_tone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def open_wizard() -> ApplianceSetupService:
        return ApplianceSetupService(
            workspace=tmp_path / "wizard", runtime_root=tmp_path / "runtime",
            repo_root=Path(__file__).resolve().parents[3], dry_run_apply=True,
            http_get_json=lambda _url: (0, None),
        )

    wizard = open_wizard()
    mp = wizard._model_providers_dir()
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(mp))
    note = "Geef je eigen mening als ik om advies vraag."
    axes = {"humour_style": "droog_gevat", "opinion": "eigenwijs_eerlijk"}
    wizard.save_character({
        "preset_id": "warm_huisgenoot", "personality_axes": axes,
        "persona_note": note, "custom_rules": "Houd rekening met de buren.",
    })
    before = json.loads((mp / "eva-character-live.json").read_text(encoding="utf-8"))
    prompt = _live_eva_profile_instructions()
    assert note in prompt and "Houd rekening met de buren." in prompt
    assert all(ex["eva"] in prompt for ex in before["example_responses"])
    change = wizard._record_living_undo("Change tone")
    wizard.save_character({"preset_id": "kalm_zorgvuldig"})
    assert note not in _live_eva_profile_instructions()

    reopened = open_wizard()
    reopened.undo_living_change(change)
    restored = reopened._load_character()
    for field in ("personality_axes", "persona_note", "example_responses"):
        assert restored[field] == before[field]
    assert _live_eva_profile_instructions() == prompt


@pytest.mark.parametrize("remark", [
    "Het was gezellig.", "Die film had droge humor.", "Gezellig!",
    "Doe de verwarming iets warmer.", "Wees niet speelser.",
])
def test_casual_remark_does_not_change_personality(remark: str) -> None:
    from eva.application.living_onboarding import (
        detect_living_intent,
        parse_awakening_utterance,
    )

    assert detect_living_intent(remark)["kind"] == "none"
    assert parse_awakening_utterance(remark, current_owner="Ada", current_eva_name="Eva")["preset_hint"] is None


def test_rule_edits_and_brevity_do_not_reset_profile(tmp_path: Path) -> None:
    wizard = ApplianceSetupService(
        workspace=tmp_path / "wizard", runtime_root=tmp_path / "runtime",
        repo_root=Path(__file__).resolve().parents[3], dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    wizard.save_character({
        "preset_id": "warm_huisgenoot", "persona_note": "Geef je eigen mening.",
        "personality_axes": {"opinion": "eigenwijs_eerlijk", "humour_style": "droog_gevat"},
    })
    before = wizard._load_character()
    wizard.handle_living_turn({"text": "Eva, antwoord voortaan bondiger."})
    wizard.handle_living_turn({"text": "Huisregel: zet geen muziek aan na negen uur."})
    assert "muziek" in wizard._load_character()["custom_rules"]
    current = wizard._read_household_view()["eva_profile"]["household_rules"]
    editable = [rule for rule in current if not wizard._is_core_safety_rule(rule)]
    wizard.remove_household_rule(next(i for i, rule in enumerate(editable) if "muziek" in rule))
    after = wizard._load_character()
    assert "muziek" not in after["custom_rules"]
    for field in ("personality_axes", "persona_note", "example_responses"):
        assert after[field] == before[field]
    assert "bondig" in wizard._read_household_view()["eva_profile"]["tone_guidelines"]
    wizard.handle_living_turn({"text": "Minder vaak storen."})
    assert wizard._load_character()["proactivity"] == "quiet"
