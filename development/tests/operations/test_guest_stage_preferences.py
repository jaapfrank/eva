"""Guest Stage turns must never enter private profile, shortcut or module handling."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.operations.appliance_setup import ApplianceSetupService


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    service = ApplianceSetupService(
        workspace=tmp_path / "wizard", runtime_root=tmp_path / "runtime",
        repo_root=Path(__file__).resolve().parents[3], dry_run_apply=True,
        codex_auth_file=tmp_path / "codex" / "auth.json", http_get_json=lambda _url: (0, None),
    )
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(service._model_providers_dir()))
    state = service._load_state()
    state["profile"].update(owner_name="Ownerfixture", family_members=["Childfixture"])
    service._save_state(state)
    service.save_character({"preset_id": "nuchter_direct", "persona_note": "Privatefixture"})
    return service


def _guest_payload(wizard, guest) -> dict[str, object]:
    if guest == "wall":
        path = wizard._model_providers_dir() / "biometric-voiceprints.json"
        path.write_text(json.dumps({"profiles": {"owner-test": {"samples": 1}}}), encoding="utf-8")
        return {"channel": "🖥️ Wandscherm"}
    if guest == "unknown":
        return {"channel": "🎙️ Live Spraak", "speaker_match": {"status": "unknown_voice"}}
    if guest == "unmatched":
        return {"speaker_match": {"matched": False, "enrolled_count": 1}}
    wizard.set_guest_mode(enabled=True)
    return {}


@pytest.mark.parametrize("guest", ["wall", "unknown", "unmatched", "manual"])
def test_guest_turns_never_apply_preferences_or_local_actions(wizard, guest, monkeypatch):
    payload = _guest_payload(wizard, guest)
    before = wizard._load_state()
    profile = wizard._load_character()
    rules = wizard._read_household_view()["eva_profile"]

    def unexpected(*args, **kwargs):
        pytest.fail("guest reached a private shortcut or action")

    monkeypatch.setattr(wizard._fastpath, "try_fast_conversational_turn", unexpected)
    monkeypatch.setattr(wizard, "toggle_stage_module", unexpected)
    monkeypatch.setattr(wizard, "_record_living_undo", unexpected)
    monkeypatch.setattr(wizard, "_enroll_member_pcm_if_valid", unexpected)
    for command in [
        {"text": "Ik ben Anna en ik woon met Sam.", "audio_pcm_b64": "AA==", "enroll_voice": True},
        {"text": "Huisregel: zet geen muziek aan na negen uur."},
        {"text": "Gebruik voortaan droge humor."},
        {"text": "Activeer de module Telegram."},
        {"text": "Jij heet voortaan Ada."},
        {"preset_id": "warm_huisgenoot"},
        {"text": "Hoi Eva!"},
    ]:
        out = wizard.handle_living_turn({**payload, **command})
        assert out["reply_text"] and not out["applied_changes"] and not out["voice_enrolled"]
        assert "fixture" not in json.dumps(out)
    assert wizard._load_state() == before
    assert wizard._load_character() == profile
    assert wizard._read_household_view()["eva_profile"] == rules


@pytest.mark.parametrize("guest", ["wall", "unknown", "manual"])
def test_guest_stream_delivers_only_guest_reply(wizard, guest, monkeypatch):
    payload = _guest_payload(wizard, guest)
    seen = []

    def core(text, *, audience_mode):
        seen.append((text, audience_mode))
        return "Leuk dat je er bent.", None

    monkeypatch.setattr(wizard, "_runtime_health", lambda: {"core_ready": True})
    monkeypatch.setattr(wizard, "_try_core_conversation_turn", core)
    monkeypatch.setattr(wizard._fastpath, "try_fast_conversational_turn", lambda *a, **k: pytest.fail("shortcut"))
    wizard.dry_run_apply = False
    for text in ("Hoi Eva!", "Gebruik voortaan droge humor."):
        rows = [json.loads(row) for row in wizard.stream_living_turn_ndjson({
            **payload, "text": text + "\n[Eerder in dit lopende spraakgesprek: Privatefixture]",
        })]
        assert seen.pop() == (text, "guest")
        assert rows[-1]["reply_text"] == "Leuk dat je er bent."
        assert not rows[-1]["applied_changes"] and "fixture" not in json.dumps(rows)


def test_paired_dashboard_can_exit_guest_mode_but_voice_and_wall_cannot(wizard):
    client = TestClient(create_appliance_wizard_app(wizard), client=("127.0.0.1", 51000),
                        headers={"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"})
    api = "/internal/v1/appliance"
    assert client.post(api + "/pair", json={"code": wizard.initial_pairing_code()}).status_code == 204
    wizard.set_guest_mode(enabled=True)
    for payload in [
        {"channel": "🖥️ Wandscherm"}, {"channel": "🎙️ Live Spraak"},
        {"speaker_match": {"status": "unknown_voice"}}, {"text": "Hoe zet ik de gastmodus uit?"},
    ]:
        reply = client.post(api + "/living/turn", json={"text": "Zet de gastmodus uit", **payload})
        assert reply.status_code == 200 and not reply.json()["applied_changes"]
        assert wizard._load_state()["guest_mode_active"]
    off = client.post(api + "/living/turn", json={"text": "Eva, zet de gastmodus uit."})
    assert off.status_code == 200 and not off.json()["stage"]["household"]["guest_mode_active"]
    changed = client.post(api + "/living/turn", json={"preset_id": "warm_huisgenoot"})
    assert changed.status_code == 200 and wizard._load_character()["preset_id"] == "warm_huisgenoot"


def test_observed_unknown_speaker_cannot_change_rules(wizard, monkeypatch):
    monkeypatch.setattr(wizard, "_observe_speaker_pcm_if_valid", lambda _: {"status": "unknown_voice"})
    out = wizard.handle_living_turn({"text": "Huisregel: geen muziek voor zevenen.", "audio_pcm_b64": "AA=="})
    assert not out["applied_changes"] and "fixture" not in json.dumps(out)
    assert "muziek" not in wizard._load_character()["custom_rules"]


def test_unknown_speaker_cannot_replay_an_owners_cached_answer(wizard, monkeypatch):
    payload = {"channel": "🎙️ Live Spraak", "text": "Wat gaan we vandaag doen?"}
    monkeypatch.setattr(wizard._fastpath, "try_fast_conversational_turn", lambda *a, **k: {"reply_text": "Ownerfixture"})
    assert wizard.handle_living_turn(payload)["reply_text"] == "Ownerfixture"
    guest = wizard.handle_living_turn({**payload, "speaker_match": {"status": "unknown_voice"}})
    assert not guest.get("coalesced_duplicate") and "fixture" not in json.dumps(guest)


def test_unverified_wall_hint_does_not_override_enrolled_voiceprints(wizard):
    wall = _guest_payload(wizard, "wall")
    wall["speaker_match"] = {"status": "household_voice_candidate", "member_id": "owner-test"}
    assert not wizard.handle_living_turn({**wall, "preset_id": "warm_huisgenoot"})["applied_changes"]
    assert wizard._load_character()["preset_id"] == "nuchter_direct"


def test_recent_unrecognised_live_speaker_does_not_inherit_owner(wizard, monkeypatch):
    monkeypatch.setattr(wizard, "_recent_live_speaker_match", lambda **_: {"status": "unknown_voice"})
    out = wizard.handle_living_turn({"text": "Ik ben Anna en ik woon met Sam.", "channel": "🎙️ Live Spraak"})
    assert not out["applied_changes"] and "fixture" not in json.dumps(out)


@pytest.mark.parametrize("reason", ["manual", "unknown", "different_client", "wall"])
def test_webrtc_checks_audience_before_building_household_context(wizard, monkeypatch, reason):
    if reason in {"manual", "wall"}:
        _guest_payload(wizard, reason)
    else:
        match = {"status": "unknown_voice"} if reason == "unknown" else {
            "status": "household_voice_candidate", "client_id": "display_other", "member_id": "owner-test",
        }
        monkeypatch.setattr(wizard, "_recent_live_speaker_match", lambda **_: match)
    monkeypatch.setattr(wizard, "_fast_realtime_stage_snapshot", lambda *_: pytest.fail("private snapshot"))
    seen = []
    def negotiate(**kwargs):
        seen.append(kwargs["stage_snapshot"])
        return {"ok": True, "session_id": "stub"}

    monkeypatch.setattr(wizard._realtime_hub, "negotiate_openai_or_codex_webrtc", negotiate)
    wizard.start_realtime_webrtc_session({"offer_sdp": "v=0", "client_id": "display_target"})
    snapshot, = seen
    assert snapshot["household"]["guest_mode_active"]
    assert "fixture" not in repr(snapshot)


@pytest.mark.parametrize("member,private", [("owner-test", True), ("child-test", False), ("", False)])
def test_shared_voice_only_loads_personal_profile_for_matched_owner(wizard, monkeypatch, member, private):
    from eva.operations.voice_speaker_routing import voice_session_snapshot

    match = {"status": "household_voice_candidate", "member_id": member, "client_id": "display_1"} if member else None
    monkeypatch.setattr(wizard, "_recent_live_speaker_match", lambda **_: match)
    members = [
        {"member_id": "owner-test", "role": "gezinshoofd", "status": "active"},
        {"member_id": "child-test", "role": "gezin", "status": "active"},
    ]
    monkeypatch.setattr(wizard, "_read_household_view", lambda: {"members": members})
    monkeypatch.setattr(wizard, "_fast_realtime_stage_snapshot", lambda state: {"private": True})
    snap = voice_session_snapshot(wizard, wizard._load_state(), "display_1")
    assert bool(snap.get("private")) is private
    if private:
        members[0]["status"] = "revoked"
        assert not voice_session_snapshot(wizard, wizard._load_state(), "display_1").get("private")
        members[0]["status"] = "active"
        wizard.set_guest_mode(enabled=True)
        assert not voice_session_snapshot(wizard, wizard._load_state(), "display_1").get("private")
