"""Simulate local speaker checks and the shared live monitor without a real microphone."""
from __future__ import annotations

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application.holostage import HoloStageManager
from eva.operations.appliance_setup import ApplianceSetupError, ApplianceSetupService
from eva.operations.voice_speaker_routing import (
    clear_live_speaker_match,
    start_async_speaker_probe,
)

CLIENT = "display_fixture"
OWNER = {"status": "household_voice_candidate", "member_id": "owner-test", "display_name": "Testnaam",
         "similarity_ppm": 926000, "margin_ppm": 260000, "f0_median_hz": 123.4}
UNKNOWN = {"status": "unknown_voice", "reason": "f0_pitch_mismatch"}
TIE = {"status": "unknown_voice", "reason": "ambiguous_household"}
SILENCE = {"status": "no_speech", "reason": "silero_vad_no_speech"}
CLIP = base64.b64encode(b"ab" * 6400).decode()


@pytest.fixture
def live(tmp_path, monkeypatch):
    service = object.__new__(ApplianceSetupService)
    service.dry_run_apply = False
    service.runtime_root = tmp_path
    monkeypatch.setattr(service, "_load_state", dict)
    member = {"member_id": OWNER["member_id"], "display_name": OWNER["display_name"],
              "role": "gezinshoofd", "status": "active"}
    monkeypatch.setattr(service, "_read_household_view", lambda: {"members": [member]})
    monkeypatch.setattr(service, "_lock", Lock(), raising=False)
    monkeypatch.setattr(service, "_model_providers_dir", lambda: tmp_path)
    stage = Mock(return_value={"not_for_live_monitor": True})
    monkeypatch.setattr(service, "living_stage_snapshot", stage)
    fusion = HoloStageManager(tmp_path).biometrics
    match = Mock(return_value=OWNER)
    monkeypatch.setattr(fusion.speaker, "match_pcm", match)
    return SimpleNamespace(service=service, stage=stage, fusion=fusion, match=match,
                           request={"client_id": CLIENT, "audio_pcm_b64": CLIP, "monitor_only": True})


def test_light_probe_has_no_stage_or_biometric_diagnostics_and_wizard_keeps_its_view(live):
    result = live.service.check_living_voice(live.request)
    assert result == {"ok": True, "match": {"status": "household_voice_candidate",
        "member_id": "owner-test", "display_name": "Testnaam", "similarity_pct": 93}}
    live.stage.assert_not_called()
    live.match.assert_called_once_with(base64.b64decode(CLIP))
    assert CLIP not in json.dumps(result)
    assert type(result["match"]) is dict and type(live.service._latest_live_speaker_match[1]) is dict
    assert live.fusion._last_household_candidate["member_id"] == "owner-test"
    for extra in ({}, {"monitor_only": "yes"}):
        response = live.service.check_living_voice({"audio_pcm_b64": CLIP, **extra})
        assert response["stage"] == live.stage.return_value and response["match"] == dict(OWNER, similarity_pct=93)


def test_wall_hides_revoked_owner_even_when_voiceprint_still_matches(live, monkeypatch):
    monkeypatch.setattr(live.service, "_read_household_view", lambda: {"members": []})
    assert live.service.check_living_voice(live.request) == {"ok": True, "match": {"status": "unknown_voice"}}


def test_scoring_alone_does_not_change_presence_and_direct_fusion_still_applies_it(live):
    live.match.return_value = UNKNOWN
    probe = live.service._observe_speaker_pcm_if_valid(CLIP)
    assert probe["status"] == "unknown_voice"
    assert live.fusion.is_privacy_shield_active() == (False, "")
    assert live.fusion.observe_voice_pcm(base64.b64decode(CLIP)) == UNKNOWN
    assert live.fusion.is_privacy_shield_active() == (True, "unknown_voice_present")
    live.match.return_value = OWNER
    live.service.check_living_voice(live.request)
    assert live.fusion.is_privacy_shield_active() == (False, "")


@pytest.mark.parametrize("old,new", [(OWNER, UNKNOWN), (UNKNOWN, OWNER)])
@pytest.mark.parametrize("slow_monitor", [True, False])
def test_slow_first_probe_cannot_set_or_clear_a_newer_shield(live, old, new, slow_monitor, capsys):
    entered, release = Event(), Event()

    def compare(pcm):
        if not entered.is_set():
            entered.set()
            if not release.wait(5):
                raise TimeoutError
            return dict(old)
        return dict(new)

    live.match.side_effect = compare
    service = live.service
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = None
        if slow_monitor:
            first = pool.submit(service.check_living_voice, live.request)
        else:
            start_async_speaker_probe(service, CLIP, client_id=CLIENT)
        try:
            assert entered.wait(2)
            prior = service._voice_check_inflight
            if slow_monitor:
                start_async_speaker_probe(service, CLIP, client_id=CLIENT)
                current = service._voice_check_inflight
                if current is not None:
                    assert current.wait(2)
            else:
                assert service.check_living_voice(live.request)["match"]["status"] == new["status"]
            assert service._latest_live_speaker_match[1]["status"] == new["status"]
        finally:
            release.set()
        if first is not None:
            assert first.result(timeout=2) == {"ok": True, "match": {"status": "superseded"}}
        assert prior.wait(2)
    assert service._voice_check_inflight is None
    assert service._latest_live_speaker_match[1]["status"] == new["status"]
    assert live.fusion.is_privacy_shield_active()[0] is (new == UNKNOWN)
    assert bool(live.fusion._last_household_candidate) is (new == OWNER)
    assert live.match.call_count == 2
    live.stage.assert_not_called()
    logs = capsys.readouterr()
    assert "Testnaam" not in logs.out + logs.err and CLIP not in logs.out + logs.err


@pytest.mark.parametrize("manual", [True, False])
def test_voice_never_overrides_an_active_manual_or_visual_shield(live, manual):
    reason = "manual_owner_lock" if manual else "unknown_bystander"
    live.fusion._manual_shield_lock = manual
    live.fusion._shield_until = datetime.now(UTC) + timedelta(seconds=30)
    live.fusion._shield_reason = reason
    for observed in (UNKNOWN, OWNER):
        live.match.return_value = observed
        result = live.service.check_living_voice(live.request)
        assert result["match"]["status"] == "unknown_voice" and "display_name" not in result["match"]
        assert live.fusion.is_privacy_shield_active() == (True, reason)


def test_stopping_during_verification_does_not_reopen_access(live):
    live.match.return_value = UNKNOWN
    live.service.check_living_voice(live.request)

    def stopped(_):
        clear_live_speaker_match(live.service)
        return OWNER

    live.match.side_effect = stopped
    assert live.service.check_living_voice(live.request)["match"] == {"status": "superseded"}
    assert live.fusion.is_privacy_shield_active() == (True, "unknown_voice_present")
    assert live.service._latest_live_speaker_match is None


def test_noise_and_invalid_pcm_do_not_publish_or_leave_the_probe_pending(live):
    live.match.return_value = {"status": "no_speech", "reason": "silero_vad_no_speech"}
    assert live.service.check_living_voice(live.request)["match"]["status"] == "no_speech"
    for invalid in ("not-base64", base64.b64encode(b"x" * 6399).decode()):
        with pytest.raises(ApplianceSetupError):
            live.service.check_living_voice({**live.request, "audio_pcm_b64": invalid})
    assert live.service._voice_check_inflight is None
    assert not getattr(live.service, "_latest_live_speaker_match", None)
    live.match.assert_called_once()
    live.stage.assert_not_called()


def test_no_name_on_administrative_guest_mode_and_no_previous_identity_after_an_inconclusive_check(live, monkeypatch):
    monkeypatch.setattr(live.service, "_load_state", lambda: {"guest_mode_active": True})
    assert live.service.check_living_voice(live.request)["match"] == {"status": "unknown_voice"}
    live.match.return_value = {"status": "no_speech"}
    live.service.check_living_voice(live.request)
    assert live.service._recent_live_speaker_match() is None


def _wall_probe(live, key, sample, *, session="wall1", client=CLIENT):
    from eva.operations.voice_speaker_routing import finish_speaker_turn

    live.match.return_value = sample
    response = live.service.check_living_voice({
        **live.request, "client_id": client, "speaker_turn": f"{session}:{key}",
    })
    if sample != OWNER:
        assert not {"member_id", "display_name"}.intersection(response["match"])
    finish_speaker_turn(live.service, session, input_id=key)
    return live.fusion.snapshot()


def test_ambiguous_wall_sequence_forgets_name_without_flipping_board(live):
    from eva.operations.voice_speaker_routing import bind_live_call_client

    bind_live_call_client(live.service, session_id="wall1", client_id=CLIENT)
    assert _wall_probe(live, "first", OWNER)["household_candidate"]["member_id"] == "owner-test"
    for index, sample in enumerate((TIE, TIE, SILENCE, TIE, SILENCE)):
        snapshot = _wall_probe(live, f"sample{index}", sample)
        assert not snapshot["privacy_shield_active"]
        assert snapshot["household_candidate"] is None
        assert live.service._recent_live_speaker_match() is None
    confirmed = _wall_probe(live, "confirmed", OWNER)
    assert not confirmed["privacy_shield_active"]
    assert confirmed["household_candidate"]["member_id"] == "owner-test"


@pytest.mark.parametrize("event", ["unknown", "session", "client", "reconnect", "expired"])
def test_wall_shield_requires_the_same_uninterrupted_verified_window(live, monkeypatch, event):
    from eva.operations import voice_speaker_routing as routing

    now = routing.time.monotonic()
    clock = Mock(return_value=now)
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=clock))
    session, client = "wall1", CLIENT
    routing.bind_live_call_client(live.service, session_id=session, client_id=client)
    assert _wall_probe(live, "begin", OWNER)["household_candidate"]
    if event == "expired":
        for offset, sample in ((25, TIE), (30, SILENCE), (34.99, TIE)):
            clock.return_value = now + offset
            assert not _wall_probe(live, f"input{int(offset)}", sample)["privacy_shield_active"]
        clock.return_value = now + 35.01
    elif event != "unknown":
        if event == "reconnect":
            clear_live_speaker_match(live.service, session_id=session)
        elif event == "session":
            session = "wall2"
        else:
            client = "other_client"
        routing.bind_live_call_client(live.service, session_id=session, client_id=client)
    snapshot = _wall_probe(live, "next", UNKNOWN if event == "unknown" else TIE,
                           session=session, client=client)
    assert snapshot["household_candidate"] is None
    assert live.fusion.is_privacy_shield_active() == (True, "unknown_voice_present")


@pytest.mark.parametrize("manual", [True, False])
def test_ambiguous_sequence_keeps_manual_and_visual_protection(live, manual):
    from eva.operations.voice_speaker_routing import bind_live_call_client

    bind_live_call_client(live.service, session_id="wall1", client_id=CLIENT)
    _wall_probe(live, "begin", OWNER)
    if manual:
        live.fusion.set_manual_privacy_shield(True)
    else:
        live.fusion._shield_until = datetime.now(UTC) + timedelta(seconds=30)
        live.fusion._shield_reason = "unknown_bystander"
    for i, sample in enumerate((TIE, TIE, SILENCE, OWNER)):
        _wall_probe(live, f"sample{i}", sample)
        expected = "manual_owner_lock" if manual else "unknown_bystander"
        assert live.fusion.is_privacy_shield_active() == (True, expected)


def test_silence_only_concludes_its_own_bound_input(live):
    from eva.operations.voice_speaker_routing import bind_live_call_client, finish_speaker_turn

    bind_live_call_client(live.service, session_id="wall1", client_id=CLIENT)
    live.service.check_living_voice({**live.request, "speaker_turn": "wall1:first"})
    finish_speaker_turn(live.service, "wall1", input_id="first")
    live.match.return_value = {"status": "no_speech", "reason": "silero_vad_no_speech"}
    for cid, tag in [(CLIENT, "wall1:first"), ("other", "wall1:second"), (CLIENT, "else:second"), (CLIENT, "")]:
        live.service.check_living_voice({**live.request, "speaker_turn": tag, "client_id": cid})
        assert live.fusion.snapshot()["household_candidate"]["member_id"] == "owner-test"
        assert live.service._recent_live_speaker_match() is None
    live.fusion.set_manual_privacy_shield(True)
    response = live.service.check_living_voice({**live.request, "speaker_turn": "wall1:second"})
    assert response["match"] == {"status": "no_speech", "similarity_pct": 0}
    assert live.fusion.snapshot()["household_candidate"] is None
    assert live.fusion.snapshot()["privacy_shield_active"]
    assert live.service._recent_live_speaker_match() is None


def test_core_and_audio_library_agree_on_all_microphone_states():
    from itertools import product
    from eva.application.task_runtime import engine
    from eva.operations.native_rust_bridge import get_native_rust_lib

    import ctypes

    lib = get_native_rust_lib()
    if lib is None or not getattr(lib, "eva_voice_gate_v1", None):
        pytest.skip("native microphone gate unavailable")
    lib.eva_voice_gate_v1.argtypes = [ctypes.c_double] * 3 + [ctypes.c_uint8] * 7
    lib.eva_voice_gate_v1.restype = ctypes.c_int32
    outcomes = ("wait", "ready", "other_client", "probe_no_result", "probe_timeout",
                "sample_expired", "different_turn", "sample_already_used", "no_sample")
    for latest, claimed, source in product((0., 1., 2.), (0., 1., 2.), range(3)):
        for flags in product((False, True), repeat=6):
            args = (latest, 1., claimed, source, *flags)
            code = lib.eva_voice_gate_v1(*args)
            assert 0 <= code < len(outcomes)
            assert engine().sample_decision(*args) == outcomes[code]
