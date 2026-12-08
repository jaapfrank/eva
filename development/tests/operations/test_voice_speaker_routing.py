"""Tests for voice-verified speaker routing on shared wall live calls (#191)."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

from eva.operations.voice_speaker_routing import (
    prepare_shared_voice_core_turn,
    start_async_speaker_probe,
)


class _StubService:
    def __init__(self, mp_dir: Path, *, guest_mode: bool = False, match: dict[str, Any] | None = None) -> None:
        self._mp_dir = mp_dir
        self._guest_mode = guest_mode
        self._match = match
        self.dry_run_apply = False
        self._voice_check_inflight = None
        self._latest_live_speaker_match = None
        self.recorded_clients: list[str] = []

    def _load_state(self) -> dict[str, Any]:
        return {"living": {"guest_mode_active": self._guest_mode}}

    def _model_providers_dir(self) -> Path:
        return self._mp_dir

    def _recent_live_speaker_match(self, *, max_age_s: float = 28.0) -> dict[str, Any] | None:
        _ = max_age_s
        return self._match

    def _resolve_living_turn_audience(
        self,
        speaker_match: dict[str, Any] | None,
        *,
        guest_mode_active: bool,
        shared_wall: bool = False,
    ) -> tuple[str, str | None]:
        _ = shared_wall
        if guest_mode_active or not speaker_match:
            return "guest", None
        mid = str(speaker_match.get("member_id") or "")
        if mid.startswith("owner"):
            return "owner", None
        if mid.startswith("family-"):
            return "household_member", mid
        return "guest", None

    def _observe_speaker_pcm_if_valid(self, pcm_b64: str) -> dict[str, Any] | None:
        _ = pcm_b64
        return {
            "status": "household_voice_candidate",
            "member_id": "owner-jaap",
            "display_name": "Jaap",
            "similarity_pct": 93,
        }

    def _record_active_voice_client(self, client_id: Any) -> None:
        if client_id:
            self.recorded_clients.append(str(client_id))


def test_prepare_shared_voice_core_turn_enforces_voice_verification_and_privacy(tmp_path: Path) -> None:
    # 1. Verified owner voice -> owner audience + speaker tag, prior speaker context stripped
    svc_owner = _StubService(
        tmp_path,
        match={"status": "household_voice_candidate", "member_id": "owner-jaap", "display_name": "Jaap", "similarity_pct": 94},
    )
    prompt, aud, mid = prepare_shared_voice_core_turn(
        svc_owner,
        "Wat staat er morgen op de agenda?\n[Eerder in dit lopende spraakgesprek: oud context]",
    )
    assert aud == "owner" and mid is None
    assert "Jaap (94% stemmatch)" in prompt
    assert prompt.endswith("Wat staat er morgen op de agenda?")
    assert "oud context" not in prompt

    # 2. Verified household member -> household_member audience + member_id
    svc_fam = _StubService(
        tmp_path,
        match={"status": "household_voice_candidate", "member_id": "family-lola", "display_name": "Lola", "similarity_pct": 91},
    )
    prompt, aud, mid = prepare_shared_voice_core_turn(svc_fam, "Wat staat er op de gezinsagenda?")
    assert aud == "household_member" and mid == "family-lola"
    assert "Lola (91% stemmatch)" in prompt

    # 3. Unverified / unknown / manual privacy shield / biometric shield -> fail-closed guest
    for svc in (
        _StubService(tmp_path, match=None),
        _StubService(tmp_path, match={"status": "unknown_voice", "similarity_pct": 41}),
        _StubService(tmp_path, guest_mode=True, match={"status": "household_voice_candidate", "member_id": "owner-jaap", "display_name": "Jaap", "similarity_pct": 95}),
    ):
        p2, a2, m2 = prepare_shared_voice_core_turn(svc, "Lees mijn agenda")
        assert (p2, a2, m2) == ("Lees mijn agenda", "guest", None)

    # 4. Biometric privacy shield file also forces guest fail-closed
    (tmp_path / "household-head-state.json").write_text(
        json.dumps({"guest_mode_active": True}), encoding="utf-8",
    )
    p3, a3, m3 = prepare_shared_voice_core_turn(svc_owner, "Lees mijn agenda")
    assert (p3, a3, m3) == ("Lees mijn agenda", "guest", None)


def test_start_async_speaker_probe_records_match_and_respects_newer_result(tmp_path: Path) -> None:
    svc = _StubService(tmp_path)
    start_async_speaker_probe(svc, "AAAA", client_id="wall_test")
    ev = svc._voice_check_inflight
    if ev is not None:
        ev.wait(timeout=2.0)
    assert isinstance(svc._latest_live_speaker_match, tuple)
    assert svc._latest_live_speaker_match[1]["member_id"] == "owner-jaap"
    assert svc.recorded_clients == ["wall_test"]

    # Newer voice-check result must not be clobbered by an older slower probe
    svc2 = _StubService(tmp_path)
    svc2._latest_live_speaker_match = (time.monotonic() + 60.0, {"status": "unknown_voice", "similarity_pct": 0})
    start_async_speaker_probe(svc2, "AAAA", client_id="wall_test")
    ev2 = svc2._voice_check_inflight
    if ev2 is not None:
        ev2.wait(timeout=2.0)
    assert svc2._latest_live_speaker_match[1]["status"] == "unknown_voice"
