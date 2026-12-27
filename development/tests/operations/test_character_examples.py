"""Eva's recognisable character in ordinary conversation (#339, #73): examples, grounding and what reaches the model."""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import Any

import pytest

from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.character_examples import GROUNDING_RULE, build_example_responses

_HUMOUR = ("subtiel_warm", "droog_gevat", "speels_plagerig")
_OPINION = ("volgend", "meedenkend", "eigenwijs_eerlijk")
_BRIEF = ("kort_krachtig", "vlot_natuurlijk", "warm_verhalend")


def test_examples_cover_social_opinion_and_serious_without_invented_facts_or_standard_closers() -> None:
    banned = re.compile(r"graden|geregeld|in huis|gezinsbord|zal ik|kan ik|laat het me weten|\d", re.IGNORECASE)
    for humour, opinion in itertools.product(_HUMOUR, _OPINION):
        examples = build_example_responses("Jaap", humour, opinion)
        assert [e["scene"] for e in examples] == ["Gewoon gezellig praten", "Eigen mening geven", "Even serieus luisteren"]
        for ex in examples:
            assert ex["eva"].strip() and ex["user"].strip()
            assert not banned.search(ex["eva"]), ex["eva"]  # no weather/stock/action claims, no help offer
            assert not ex["eva"].rstrip().endswith("?"), ex["eva"]  # no standard closing question
        assert "Jaap" in examples[2]["eva"] and "humor" not in examples[2]["eva"].lower()  # serious stays serious


def test_examples_follow_the_chosen_axes_and_blank_owner_is_safe() -> None:
    social = {h: build_example_responses("Jaap", h, "volgend")[0]["eva"] for h in _HUMOUR}
    assert len(set(social.values())) == 3
    opinions = {o: build_example_responses("Jaap", "subtiel_warm", o)[1]["eva"] for o in _OPINION}
    assert len(set(opinions.values())) == 3
    assert "niet afzeggen" in opinions["eigenwijs_eerlijk"]  # an actual own opinion
    assert build_example_responses("  ", "droog_gevat", "meedenkend")[0]["eva"].startswith("Goedemorgen hé")


def test_tone_guidelines_keep_the_grounding_rule_even_when_the_owner_override_trims_the_tail() -> None:
    long_note = "x" * 280
    for humour, opinion, brevity in itertools.product(_HUMOUR, _OPINION, _BRIEF):
        rich: dict[str, Any] = ApplianceSetupService._synthesize_rich_character_details(
            display_name="Eva", owner_name="Jaap", family_members=["Lola"], preset_id="custom",
            proactivity="balanced", temperament=["warm", "lief", "zorgzaam", "nieuwsgierig"],
            voice_qualities=["natuurlijk", "vriendelijk", "speels", "eigenwijs", "nieuwsgierig", "vlot", "jong"],
            humour="licht en droog",
            axes={"energy": "levendig", "humour_style": humour, "brevity": brevity, "opinion": opinion, "proactivity": "balanced"},
            persona_note=long_note,
        )
        tone = rich["tone_guidelines"]
        assert len(tone) <= 600  # HouseholdHeadSettings rejects longer spreekstijl
        # `_sync_household_head_settings` may cut the base at 578-180 chars to make room for an owner preference
        assert GROUNDING_RULE in tone[:398], (humour, opinion, brevity)
        assert "Waarmee kan ik je" not in tone and len(rich["example_responses"]) == 3


def test_what_reaches_the_model_after_save_and_reload_is_the_new_character(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eva.adapters.model import pydantic_conversation as pc
    from eva.operations.appliance_realtime_voice import build_codex_v3_eva_instructions, build_realtime_eva_instructions

    rich = ApplianceSetupService._synthesize_rich_character_details(
        display_name="Eva", owner_name="Jaap", family_members=["Lola"], preset_id="custom", proactivity="balanced",
        temperament=["warm", "lief", "nieuwsgierig", "eigenwijs", "vlot"], voice_qualities=["natuurlijk", "speels", "vlot"],
        humour="licht, droog en speels", axes={"energy": "levendig", "humour_style": "droog_gevat", "brevity": "vlot_natuurlijk",
                                               "opinion": "eigenwijs_eerlijk", "proactivity": "balanced"},
        persona_note="Speels waar het past; nooit ten koste van iemand.",
    )
    live = {"contract": "EvaCharacterLive/v1", "display_name": "Eva", "preset_id": "custom", "temperament": ["warm", "eigenwijs"],
            "voice_qualities": ["natuurlijk", "speels", "vlot"], "humour": "licht, droog en speels", **rich}
    rules = ["Na 21:00 uur alleen storen als het echt dringend is"]
    (tmp_path / "eva-character-live.json").write_text(json.dumps(live), encoding="utf-8")
    (tmp_path / "household-head-state.json").write_text(json.dumps({"eva_profile": {
        "persona_summary": rich["persona_summary"], "tone_guidelines": rich["tone_guidelines"], "household_rules": rules}}), encoding="utf-8")
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    pc._read_live_json_cached.cache_clear() if hasattr(pc._read_live_json_cached, "cache_clear") else None

    core = pc._live_eva_profile_instructions()
    assert "zou ik hem niet afzeggen" in core and "Dat vind ik vervelend om te horen" in core
    assert "Buiten 7 graden" not in core and "Is geregeld" not in core and "genoeg in huis" not in core
    assert "verzin geen waarnemingen" in core and "Na 21:00 uur" in core  # explicit household preference preserved

    snap = {"eva": {"display_name": "Eva", "persona_summary": rich["persona_summary"], "tone_guidelines": rich["tone_guidelines"],
                    "example_responses": rich["example_responses"]},
            "household": {"owner_name": "Jaap", "family_members": ["Lola"], "custom_rules": rules, "guest_mode_active": False}}
    for builder in (build_realtime_eva_instructions, build_codex_v3_eva_instructions):
        text = builder(snap)
        assert "zou ik hem niet afzeggen" in text and "verzin geen waarnemingen" in text
        assert "Is geregeld" not in text and "graden" not in text.split("Voorbeelden")[-1][:600]

    # Guest limit holds: the character stays, private house rules do not
    (tmp_path / "household-guest-mode.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("eva.operations.hermes_working_memory.is_guest_mode_active_in_mp_dir", lambda _d: True)
    guest = pc._live_eva_profile_instructions()
    assert "Actieve gast-/visitegrens" in guest and "Na 21:00 uur" not in guest and "Karakterkern" in guest


_OLD_TONE = (
    "Stem & klank: natuurlijk, vriendelijk, helder, warm. Vlotte, menselijke spreektaal (meestal 1 tot 3 zinnen) "
    "zonder opsommingstekens of helpdesktaal. Tutoyeer altijd en klink NOOIT als een formele klantenservice of "
    "generieke AI (zeg nooit 'Waarmee kan ik je vandaag helpen?', 'Als AI...' of ' Laat het me weten als je nog "
    "vragen hebt'). Humorstijl: subtiele, warme Nederlandse humor op het juiste moment. Denk actief mee en noem een "
    "slimmer alternatief als dat echt helpt."
)
_WARM_CUE = "Spreek warm, huiselijk en attent, met oprechte aandacht voor het gezin."


def test_refresh_stale_tone_upgrades_generated_tone_but_keeps_the_owner_cue() -> None:
    from eva.operations.character_examples import refresh_stale_tone

    new_base = "Stem & klank: natuurlijk, vlot. Vlotte, menselijke spreektaal. " + GROUNDING_RULE + " Tutoyeer; klink nooit als klantenservice."
    upgraded = refresh_stale_tone(f"{_OLD_TONE} {_WARM_CUE}"[:580], new_base)
    assert upgraded is not None and GROUNDING_RULE in upgraded and upgraded.endswith(_WARM_CUE) and len(upgraded) <= 580
    assert refresh_stale_tone(_OLD_TONE, new_base) == new_base  # no explicit cue to keep
    assert refresh_stale_tone(new_base, new_base) is None  # already grounded
    assert refresh_stale_tone("Praat natuurlijk en menselijk Nederlands.", new_base) is None  # hand-written tone is left alone


def test_sync_replaces_a_stale_stored_tone_on_an_existing_installation(tmp_path: Path) -> None:
    from eva.application.household_head_settings import HouseholdHeadSettings

    svc = ApplianceSetupService(
        workspace=tmp_path / "ws", runtime_root=tmp_path / "rt", repo_root=Path(__file__).resolve().parents[3],
        codex_auth_file=tmp_path / "codex" / "auth.json", dry_run_apply=True, http_get_json=lambda _u: (0, None),
    )
    mp_dir = svc._model_providers_dir()
    hh = HouseholdHeadSettings(mp_dir)
    hh.update_eva_profile(
        display_name="Eva", persona_summary="Oude persoonlijkheid.", tone_guidelines=f"{_OLD_TONE} {_WARM_CUE}",
        household_rules=["Na 21:00 uur alleen storen als het echt dringend is"],
    )
    svc._sync_household_head_settings()
    prof = hh.status()["eva_profile"]
    assert GROUNDING_RULE in prof["tone_guidelines"] and prof["tone_guidelines"].endswith(_WARM_CUE)
    assert "Waarmee kan ik je" not in prof["tone_guidelines"]
    assert "Na 21:00 uur alleen storen als het echt dringend is" in prof["household_rules"]  # explicit preference kept
    svc._sync_household_head_settings()  # idempotent
    assert hh.status()["eva_profile"]["tone_guidelines"] == prof["tone_guidelines"]


def test_character_studio_preview_in_the_browser_uses_the_same_examples_as_the_model() -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML

    for humour, opinion in itertools.product(_HUMOUR, _OPINION):
        for ex in build_example_responses("Jaap", humour, opinion):
            assert ex["eva"].replace("Jaap", "${ow}") in IMMERSIVE_STAGE_HTML, ex["eva"]
    assert "Is geregeld hoor" not in IMMERSIVE_STAGE_HTML and "19,5" not in IMMERSIVE_STAGE_HTML
