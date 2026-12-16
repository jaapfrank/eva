"""A fresh live-voice session gets bounded work context, not unbound transcripts."""

from __future__ import annotations

from typing import Any


def _snapshot(*, guest: bool, with_context: bool) -> dict[str, Any]:
    snap: dict[str, Any] = {"household": {"owner_name": "Eigenaar", "guest_mode_active": guest}}
    if with_context:
        snap["recent_turns"] = [
            {"user": "Hoe staat het met de schoolportaal-koppeling?", "eva": "Ik mis nog toegang tot het portaal."},
        ]
        snap["recent_work"] = [
            {
                "status": "completed",
                "prompt": "Schoolportaal naar agenda koppelen",
                "outcome": "Droogtest met fictieve gegevens gelukt; echte toegang ontbreekt nog.",
                "steps": 10,
            }
        ]
    return snap


def test_codex_v3_instructions_include_recent_context_for_owner() -> None:
    from eva.operations.appliance_realtime_voice import build_codex_v3_eva_instructions

    base = build_codex_v3_eva_instructions(_snapshot(guest=False, with_context=False))
    instr = build_codex_v3_eva_instructions(_snapshot(guest=False, with_context=True))
    assert "RECENTE CONTEXT (eerder werk, geen lopend gesprek of toestemming)" in instr
    assert "Schoolportaal naar agenda koppelen" in instr
    assert "10 stappen" in instr
    assert instr.startswith("HARD VERPLICHTE TAALREGEL:")
    assert instr.endswith("nooit in het Engels.")
    assert len(instr) - len(base) <= 1800
    # Reference rule is always present, also without any context
    assert "VERWIJZINGEN:" in base
    assert "RECENTE CONTEXT (eerder werk, geen lopend gesprek of toestemming)" not in base


def test_recent_context_is_suppressed_in_guest_mode() -> None:
    from eva.operations.appliance_realtime_voice import (
        build_codex_v3_eva_instructions,
        build_realtime_eva_instructions,
    )

    guest_v3 = build_codex_v3_eva_instructions(_snapshot(guest=True, with_context=True))
    guest_rt = build_realtime_eva_instructions(_snapshot(guest=True, with_context=True))
    assert "RECENTE CONTEXT (eerder werk, geen lopend gesprek of toestemming)" not in guest_v3
    assert "Schoolportaal" not in guest_v3
    assert "RECENTE CONTEXT (eerder werk, geen lopend gesprek of toestemming)" not in guest_rt
    owner_rt = build_realtime_eva_instructions(_snapshot(guest=False, with_context=True))
    assert "RECENTE CONTEXT (eerder werk, geen lopend gesprek of toestemming)" in owner_rt


def test_recent_context_block_is_bounded() -> None:
    from eva.operations.appliance_realtime_voice import _build_recent_context_lines

    snap = _snapshot(guest=False, with_context=False)
    snap["recent_work"] = [{"prompt": "x" * 200, "outcome": "y" * 240} for _ in range(40)]
    lines = _build_recent_context_lines(snap)
    assert lines and lines[0].startswith("RECENTE CONTEXT")
    assert sum(len(line) + 1 for line in lines) <= 1800 + 1


def test_shared_snapshot_conversation_text_is_never_used_for_new_voice_sessions() -> None:
    from eva.operations.appliance_realtime_voice import (
        build_codex_v3_eva_instructions,
        build_realtime_eva_instructions,
    )

    snap = _snapshot(guest=False, with_context=True)
    for build in (build_codex_v3_eva_instructions, build_realtime_eva_instructions):
        instructions = build(snap)
        assert "Schoolportaal naar agenda koppelen" in instructions
        assert "Ik mis nog toegang tot het portaal." not in instructions


def test_realtime_prompt_normalizes_each_owner_memory_line_once(tmp_path, monkeypatch) -> None:
    import json
    from unittest.mock import patch
    from eva.operations import appliance_realtime_voice as voice

    jobs = ["  Fictieve klus   | Where: fixture", "  ", 42, "Tweede klus", "Derde klus",
            "Vierde klus", "Buiten de klussengrens"]
    prefs = ["  Fictieve voorkeur | When: fixture", "Tweede voorkeur", False, "  ",
             "Derde voorkeur", "Buiten de voorkeurengrens"]
    (tmp_path / "hermes-working-memory.json").write_text(json.dumps({
        "environment_and_active_jobs": jobs, "person_preferences": {"owner": prefs}
    }), encoding="utf-8")
    monkeypatch.setattr(voice, "model_provider_dir", lambda: tmp_path)
    for build in (voice.build_realtime_eva_instructions, voice.build_codex_v3_eva_instructions):
        with patch.object(voice, "_clean_dutch_voice_fact", wraps=voice._clean_dutch_voice_fact) as clean:
            prompt = build(_snapshot(guest=False, with_context=False))
            assert [call.args[0] for call in clean.call_args_list] == [
                value for value in (*jobs[:6], *prefs[:5]) if isinstance(value, str)
            ]
        assert "Fictieve klus · Tweede klus · Derde klus · Vierde klus" in prompt
        assert "Fictieve voorkeur · Tweede voorkeur · Derde voorkeur" in prompt
        assert "fixture" not in prompt and "Buiten de " not in prompt
        with patch.object(voice, "_clean_dutch_voice_fact", wraps=voice._clean_dutch_voice_fact) as clean:
            guest_prompt = build(_snapshot(guest=True, with_context=False))
            clean.assert_not_called()
        assert "Fictieve klus" not in guest_prompt and "Fictieve voorkeur" not in guest_prompt


def test_guest_voice_bootstrap_does_not_read_or_send_private_data(monkeypatch):
    from eva.operations import appliance_realtime_voice as voice

    def unexpected_read():
        raise AssertionError("Private profile was accessed")

    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", unexpected_read)
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", unexpected_read)
    snap = _snapshot(guest=False, with_context=True)
    snap["eva"] = {"tone_guidelines": "PrivateMarker", "example_responses": [{"eva": "PrivateMarker"}]}
    snap["household"].update(owner_name="PrivateMarker", family_members=["PrivateMarker"], custom_rules=["PrivateMarker"])
    for guest in ({"household": {**snap["household"], "guest_mode_active": True}},
                  {"guest_mode_active": True}, {"guest_shield": {"manual_enabled": True}}):
        data = {**snap, **guest}
        for build in (voice.build_codex_v3_eva_instructions, voice.build_realtime_eva_instructions):
            prompt = build(data)
            assert "gast-/visitegrens" in prompt
            assert "Schoolportaal" not in prompt
            assert "PrivateMarker" not in prompt
        primer = voice.build_codex_v3_dutch_initial_items(data)
        assert [item["role"] for item in primer] == ["developer"]
        assert "PrivateMarker" not in str(primer)
