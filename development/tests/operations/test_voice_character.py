"""Exercise the WebRTC prompt boundary without a microphone, account or network."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from eva.operations import appliance_realtime_voice as voice
from eva.operations.voice_speaker_routing import voice_session_snapshot


@pytest.fixture(autouse=True)
def isolated_character(tmp_path, monkeypatch):
    # A developer machine may also run the household installation.
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))


def _codex_start(tmp_path, monkeypatch, snapshot):
    hub = voice.RealtimeVoiceHub(tmp_path)
    monkeypatch.setattr(voice.Dial, "start_lookup", lambda self: None)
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


@pytest.mark.parametrize("selected,expected", [("  Mira  ", "Mira"), (" ", "Nova")])
def test_private_voice_name_is_consistent_across_primers_and_provider_prompts(monkeypatch, selected, expected):
    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", lambda: {"display_name": "Nova"})
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", list)
    snap = {"household": {"owner_name": "Alex", "language": "en-GB"},
            "eva": {"display_name": selected, "tone_guidelines": "PrivateTone"}}
    dev, user, assistant = voice.build_codex_v3_dutch_initial_items(snap)
    assert dev["text"].startswith("STRICT LANGUAGE RULE:")
    assert "Alex" not in dev["text"]
    assert user["text"].startswith(f"Hey {expected},")
    assert "Hi Alex!" in assistant["text"]
    for prompt in (dev["text"], voice.build_codex_v3_eva_instructions(snap),
                   voice.build_realtime_eva_instructions(snap)):
        assert f"Je bent {expected}," in prompt and "Je bent Eva" not in prompt
        assert "en-GB" in prompt and "digitale huisgenoot" in prompt
    snap["household"]["guest_mode_active"] = True
    dev, = voice.build_codex_v3_dutch_initial_items(snap)
    for prompt in (dev["text"], voice.build_codex_v3_eva_instructions(snap),
                   voice.build_realtime_eva_instructions(snap)):
        assert "Je bent Eva" in prompt and "en-GB" in prompt
        assert all(name not in prompt for name in ("Alex", "Mira", "Nova", "PrivateTone"))


def test_standby_thread_has_only_a_neutral_role_and_delegation_boundary(tmp_path, monkeypatch):
    hub = voice.RealtimeVoiceHub(tmp_path)
    monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_: ("synthetic", "account"))
    monkeypatch.setattr(hub, "_delegation_bridge", SimpleNamespace(
        new_worker=object, config_toml_text=lambda _: ""))
    monkeypatch.setattr(voice.shutil, "which", lambda _: sys.executable)
    monkeypatch.setattr(voice.subprocess, "Popen", lambda *_, **kw: object())
    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", lambda: pytest.fail("no profile in standby"))
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", lambda: pytest.fail("no owner in standby"))
    messages = []
    monkeypatch.setattr(voice, "send", lambda worker, deadline, msg: messages.append(msg))
    monkeypatch.setattr(voice, "_WarmCodexWorker", lambda **kw: SimpleNamespace(
        seq=0, temp_dir=kw["temp_dir"], set_capturing=lambda active: None,
        wait_for_rpc_id=lambda *a, **k: {"thread": {"id": "test"}}))
    worker = hub._spawn_warm_codex_worker(codex_lease_path=tmp_path / "synthetic")
    worker.temp_dir.cleanup()
    thread, = [msg["params"] for msg in messages if msg["method"] == "thread/start"]
    assert "digitale huisgenoot" in thread["baseInstructions"]
    assert "Gebruik geen ingebouwde tools" in thread["baseInstructions"]
    assert thread["sandbox"] == "read-only" and thread["dynamicTools"] == []
    assert "initialItems" not in thread and "prompt" not in thread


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


def test_dry_style_survives_the_first_item_without_a_premature_signoff(tmp_path, monkeypatch):
    import json
    from eva.application.character_style import opening_style

    monkeypatch.setattr(voice, "model_provider_dir", lambda: tmp_path)
    axes = {"humour_style": "droog_gevat"}
    (tmp_path / "eva-character-style.json").write_text(json.dumps(axes))
    start = _codex_start(tmp_path, monkeypatch, {})
    first, = start["initial_items"]
    assert first["role"] == "developer"
    assert "Neem zelf het initiatief" in first["text"]
    assert "grap of pauze is geen afscheid" in first["text"]
    for instructions in (start["instructions"], voice.build_realtime_eva_instructions({})):
        assert instructions.count(opening_style(axes)) == 1
        assert "terloops" in instructions and "doodserieus" in instructions
        assert "Was dat lekker of knaagt het?" not in instructions


def test_one_save_changes_every_surface_even_with_a_stale_screen(tmp_path, monkeypatch):
    from eva.application.character_style import opening_style
    from eva.adapters.model.pydantic_conversation import _live_eva_profile_instructions
    from eva.operations.appliance_setup import ApplianceSetupService

    wizard = ApplianceSetupService(
        workspace=tmp_path / "wizard", runtime_root=tmp_path / "runtime",
        repo_root=Path(__file__).resolve().parents[3], dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(wizard._model_providers_dir()))
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", list)
    dry = {"humour_style": "droog_gevat"}
    old_screen = {"eva": {"personality_axes": dry, "tone_guidelines": "StaleMarker"},
                  "household": {"guest_mode_active": False, "owner_name": "Alex"}}
    for choice in ("droog_gevat", "subtiel_warm", "droog_gevat"):
        wizard.save_character({"preset_id": "warm_huisgenoot", "personality_axes": {"humour_style": choice},
                               "persona_note": "PrivateMarker"})
        wizard._sync_household_head_settings(tone_override="PrivateToneOverride")
        assert "PrivateToneOverride" in _live_eva_profile_instructions(scene="dialogue")
        for snap in ({}, old_screen):
            start = _codex_start(tmp_path, monkeypatch, snap)
            for prompt in [start["instructions"], start["initial_items"][0]["text"],
                           voice.build_realtime_eva_instructions(snap)]:
                assert ("inhoudelijke spot" in prompt) == (choice == "droog_gevat")
                assert "StaleMarker" not in prompt
                if not snap:
                    assert "PrivateMarker" not in prompt
            assert ("PrivateToneOverride" in start["instructions"]) == bool(snap)
            assert "Stuur de volledige uitspraak letterlijk" in start["initial_items"][0]["text"]
            assert "Antwoord meteen zelf bij kletsen" not in start["instructions"]
        for scene in ("dialogue", "contact", "shared", "initiative", "result", "news"):
            prompt = _live_eva_profile_instructions(scene=scene)
            assert (opening_style(dry) in prompt) == (choice == "droog_gevat")
            if scene == "shared":
                assert "PrivateMarker" not in prompt


def test_realtime_envelope_carries_delivery_only_once():
    import json
    bridge = voice._LoopbackEvaVoiceBridge
    reply = 'De klok zegt "nee".'
    previous = {"role": "assistant", "content": "Spreek exact uit: " + json.dumps(reply)}
    for framed in (False, True):
        raw = "<realtime_delegation><input>Waarom?</input></realtime_delegation>" if framed else "Waarom?"
        text, speak = bridge._delegation_request({"input": [previous, {"role": "user", "content": raw}]})
        assert speak == framed
        assert text.startswith("Waarom?") and reply in text
        assert "Spreek exact uit" not in text
