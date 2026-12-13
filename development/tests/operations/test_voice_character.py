"""Exercise the WebRTC prompt boundary without a microphone, account or network."""

from types import SimpleNamespace

import pytest

from eva.operations import appliance_realtime_voice as voice
from eva.operations.voice_speaker_routing import voice_session_snapshot


def _codex_start(tmp_path, monkeypatch, snapshot):
    hub = voice.RealtimeVoiceHub(tmp_path)
    monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_: ("synthetic", "account"))
    monkeypatch.setattr(hub, "_negotiate_codex_oauth_webrtc", lambda **payload: payload)
    return hub.negotiate_openai_or_codex_webrtc(
        offer_sdp="v=0", model="gpt-realtime-2.1", voice="juniper", stage_snapshot=snapshot,
        openai_api_key=None, codex_lease_path=tmp_path / "synthetic",
    )


def _check_routes(prompt):
    assert "Antwoord meteen zelf" in prompt
    assert "meedenken, een mening, uitleg of algemene kennis" in prompt
    assert "geheugen, persoonlijke gegevens" in prompt
    assert "actuele bron" in prompt
    assert "Hoe werkt dimmen?" in prompt and "Kan dat licht zachter?" in prompt
    assert "ingebouwde delegatie aan Eva Core" in prompt
    assert "Alleen de server controleert per beurt identiteit en rechten" in prompt
    assert "geen weigering, belofte of wachtzin" in prompt
    assert "Een opdracht is geen achtergrondtaak" in prompt
    assert "Spreek exact uit:" in prompt


@pytest.mark.parametrize("audience", ("unknown", "guest", "empty"))
def test_public_voice_retains_character_and_server_handoff_without_private_reads(tmp_path, monkeypatch, audience):
    def forbidden(*_):
        pytest.fail("public session attempted to load private context")

    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", forbidden)
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", forbidden)
    if audience == "unknown":
        service = SimpleNamespace(_recent_live_speaker_match=lambda **_: None,
                                  _fast_realtime_stage_snapshot=forbidden)
        snap = voice_session_snapshot(service, {"profile": {"owner_name": "PrivateMarker"}}, "screen")
    elif audience == "guest":
        snap = {
            "household": {"guest_mode_active": True, "owner_name": "PrivateMarker"},
            "eva": {"language": "en-US", "persona_summary": "PrivateMarker"},
            "recent_work": [{"prompt": "PrivateMarker"}],
        }
    else:
        snap = {}
    payload = _codex_start(tmp_path, monkeypatch, snap)
    assert [item["role"] for item in payload["initial_items"]] == ["developer"]
    assert "PrivateMarker" not in str(payload)
    _check_routes(payload["instructions"])
    for prompt in (payload["instructions"], voice.build_realtime_eva_instructions(snap)):
        assert "gast-/visitegrens" in prompt and "PrivateMarker" not in prompt
        assert "Bij verdriet zachter en trager" in prompt
        assert "Bij goed nieuws" in prompt
        assert "nl-NL" in prompt


def test_known_speaker_uses_selected_voice_with_the_same_core_boundary(tmp_path, monkeypatch):
    snapshot = {
        "household": {"guest_mode_active": False, "language": "nl-NL", "owner_name": "Alex"},
        "eva": {
            "voice_qualities": ["helder", "licht"],
            "personality_axes": {"energy": "levendig", "opinion": "eigenwijs_eerlijk"},
            "example_responses": [{"user": "En die blauwe?", "eva": "Die heeft pit."}],
        },
    }
    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", lambda: {
        "voice_qualities": ["oud profiel"], "tone_guidelines": "Laat stilte vallen.",
    })
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", list)
    payload = _codex_start(tmp_path, monkeypatch, snapshot)
    _check_routes(payload["instructions"])
    assert "Hoi Alex" in payload["initial_items"][-1]["text"]
    for prompt in (payload["instructions"], voice.build_realtime_eva_instructions(snapshot)):
        assert "helder, licht" in prompt and "oud profiel" not in prompt
        assert "Laat stilte vallen." in prompt
        assert "En die blauwe?" in prompt and "Die heeft pit." in prompt
        assert "Zet vlot in" in prompt and "Durf van mening te verschillen" in prompt
    snapshot["eva"]["personality_axes"] = {"energy": "rustig", "opinion": "volgend"}
    quiet = voice.build_codex_v3_eva_instructions(snapshot)
    assert "Neem je tijd" in quiet and "Durf van mening te verschillen" not in quiet


def test_household_clock_refreshes_and_preserves_other_requests() -> None:
    from datetime import UTC, datetime

    from eva.operations.voice_speaker_routing import local_clock_reply

    service = SimpleNamespace(_load_state=lambda: {"profile": {"time_zone": "Europe/Amsterdam"}})
    for month, minute, expected in [(12, 8, "17:08"), (12, 11, "17:11"), (7, 8, "18:08")]:
        stamp = datetime(2026, month, 13, 16, minute, tzinfo=UTC)
        for text in ("Hoe laat is het?", "Hoe laat is het dan nu?", "Geef de actuele tijd.",
                     "Wat is de tijd?\n[Eerder in dit lopende spraakgesprek: verkeerde tijd]"):
            assert local_clock_reply(service, text, instant=stamp) == f"Het is nu {expected}."
    for other in ("Hoe laat is het in Londen?", "Hoe laat is het concert?", "Wat is de tijd van de trein?",
                  "Hoe laat is het en zet het licht uit", "Maak een timer", "Zet een wekker om 7 uur"):
        assert local_clock_reply(service, other) is None


def test_live_clock_requires_active_call_but_no_model_or_private_data() -> None:
    from eva.operations.voice_speaker_routing import live_codex_reply

    service = SimpleNamespace(_load_state=lambda: {"profile": {"time_zone": "Europe/Amsterdam"}},
                              _voice_call_client_bindings={"s": "wall"})
    call = SimpleNamespace(check_live=lambda: None, session_id="s")
    assert live_codex_reply(service, call, "Hoe laat is het?", pytest.fail, timeout=1).startswith("Het is nu ")
    service._voice_call_client_bindings.clear()
    assert "niet actief" in live_codex_reply(service, call, "Hoe laat is het?", pytest.fail, timeout=1)
