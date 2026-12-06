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
    assert "RECENTE CONTEXT (waar" in instr
    assert "Schoolportaal naar agenda koppelen" in instr
    assert "10 stappen" in instr
    assert instr.startswith("HARD VERPLICHTE TAALREGEL:")
    assert instr.endswith("nooit in het Engels.")
    assert len(instr) - len(base) <= 1800
    # Reference rule is always present, also without any context
    assert "VERWIJZINGEN:" in base
    assert "RECENTE CONTEXT (waar" not in base


def test_recent_context_is_suppressed_in_guest_mode() -> None:
    from eva.operations.appliance_realtime_voice import (
        build_codex_v3_eva_instructions,
        build_realtime_eva_instructions,
    )

    guest_v3 = build_codex_v3_eva_instructions(_snapshot(guest=True, with_context=True))
    guest_rt = build_realtime_eva_instructions(_snapshot(guest=True, with_context=True))
    assert "RECENTE CONTEXT (waar" not in guest_v3
    assert "Schoolportaal" not in guest_v3
    assert "RECENTE CONTEXT (waar" not in guest_rt
    owner_rt = build_realtime_eva_instructions(_snapshot(guest=False, with_context=True))
    assert "RECENTE CONTEXT (waar" in owner_rt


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
