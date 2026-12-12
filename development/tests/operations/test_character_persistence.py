"""Persistent character settings and intent boundaries in ordinary conversations."""

import json
from pathlib import Path

import pytest

from eva.adapters.model.pydantic_conversation import _live_eva_profile_instructions
from eva.operations.appliance_setup import ApplianceSetupService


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


def test_long_undo_history_remains_readable_and_reversible(tmp_path: Path) -> None:
    from eva.operations.installer_identity_storage import (
        IdentityPackLifecycleError,
        atomic_write_private,
        read_private_artifact,
    )

    wizard = ApplianceSetupService(
        workspace=tmp_path / "wizard", runtime_root=tmp_path / "runtime",
        repo_root=Path(__file__).resolve().parents[3], dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    wizard.save_character({"preset_id": "warm_huisgenoot", "persona_note": "Blijf nieuwsgierig."})
    wizard._record_living_undo("Oorspronkelijk")
    ledger = wizard._living_undo_path()
    entry = json.loads(ledger.read_bytes())["entries"][0]
    entry["character"]["custom_rules"] = "é" * 1900
    history = [{**entry, "change_id": f"previous_{i}"} for i in range(20)]
    raw = json.dumps({"entries": history}, ensure_ascii=False).encode()
    assert len(raw) > 65_536
    atomic_write_private(ledger, raw)
    change = wizard._record_living_undo("Nieuw karakter")
    assert len(json.loads(ledger.read_bytes())["entries"]) == 20
    wizard.save_character({"preset_id": "nuchter_direct"})
    wizard.undo_living_change(change)
    assert wizard._load_character()["persona_note"] == "Blijf nieuwsgierig."

    other = tmp_path / "other.json"
    atomic_write_private(other, raw)
    with pytest.raises(IdentityPackLifecycleError):
        read_private_artifact(other, label="different file")
    ledger.chmod(0o644)
    with pytest.raises(IdentityPackLifecycleError):
        read_private_artifact(ledger, label="unsafe history")
    ledger.chmod(0o600)
    ledger.write_bytes(b"x" * (20 * 65_536 + 1))
    with pytest.raises(IdentityPackLifecycleError):
        read_private_artifact(ledger, label="oversize history")
