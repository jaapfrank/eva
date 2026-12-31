"""Probe guest style on each installed voice host after private use."""

import pytest

from eva.operations import appliance_realtime_voice as voice


@pytest.mark.parametrize("guest", [{}, {"guest_mode_active": True}, {"guest_shield": {"manual_enabled": True}}])
def test_shared_voice_reopens_after_private_turn_with_only_public_style(tmp_path, monkeypatch, guest):
    """Run on the actual speech host without importing a second Telegram implementation."""
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-style.json").write_text(
        '{"humour_style":"droog_gevat", "energy":"PrivateMarker"}'
    )
    monkeypatch.setattr(voice, "model_provider_dir", lambda: tmp_path)
    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", lambda: {"display_name": "PrivateMarker"})
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", lambda: ["PrivateMarker"])
    owner = {"household": {"guest_mode_active": False, "owner_name": "PrivateMarker"}}
    assert "PrivateMarker" in voice.build_codex_v3_eva_instructions(owner)
    read = voice._read_voice_json_mtime_cached
    paths = []

    def public_only(path):
        paths.append(path)
        assert path == tmp_path / "eva-character-style.json"
        return read(path)

    monkeypatch.setattr(voice, "_read_voice_json_mtime_cached", public_only)
    monkeypatch.setattr(voice, "_load_live_character_voice_fallback", lambda: pytest.fail("private profile"))
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", lambda: pytest.fail("owner card"))
    snapshot = {**owner, **guest} if guest else {}
    for dry in (True, False):
        if not dry:
            (tmp_path / "eva-character-style.json").write_text('{"humour_style":"subtiel_warm"}')
        prompt = voice.build_codex_v3_eva_instructions(snapshot)
        first, = voice.build_codex_v3_dutch_initial_items(snapshot)
        cue, dialogue = voice.live_dialogue("Nederlands", None)
        assert "PrivateMarker" not in prompt + first["text"] + cue + dialogue
        assert ("inhoudelijke spot" in cue) == dry
        assert ("sarcasme op de inhoud" in dialogue) == dry
        assert "gast-/visitegrens" in prompt
        assert ("sarcasme op de inhoud" in prompt) == dry
        assert ("inhoudelijke spot" in first["text"]) == dry
    assert paths


def test_direct_dialogue_keeps_authority_and_examples_out_of_the_short_primer(monkeypatch):
    monkeypatch.setattr(voice, "_voice_profile", lambda _: {"personality_axes": {"humour_style": "droog_gevat"}})
    surface = "Je spreekt via het wandscherm."
    primer, prompt = voice.live_dialogue("Nederlands", surface)
    for text in (primer, prompt):
        assert text.count("Je bent Eva") == 1
        assert text.count(surface) == 1
        assert "Nederlands" in text
    assert "inhoudelijke spot" in primer
    assert "sarcasme op de inhoud" in prompt
    assert "Eva Core" in prompt and "geheugen" in prompt
    assert "geheugen" not in primer
    assert "Voorbeeld van het ritme" not in primer
    assert prompt.count("Voorbeeld van het ritme") <= 1


def test_literal_reader_uses_only_public_delivery_and_preserves_input(tmp_path, monkeypatch):
    from eva.operations.voice_core_session import media_instructions

    style = tmp_path / "eva-character-style.json"
    monkeypatch.setattr(voice, "model_provider_dir", lambda: tmp_path)
    original = voice._read_voice_json_mtime_cached

    def public_only(path):
        assert path == style
        return original(path)

    monkeypatch.setattr(voice, "_read_voice_json_mtime_cached", public_only)
    default = media_instructions(True, "Nederlands")
    microphone = media_instructions(False, "Nederlands")
    style.write_text('{"humour_style":"droog_gevat","persona_note":"PrivateMarker"}')
    supplied = media_instructions(True, "Nederlands")
    assert "dry timing" in supplied and "serious" in supplied
    assert supplied.startswith(default) and "once verbatim" in supplied
    assert "PrivateMarker" not in supplied
    assert media_instructions(False, "Nederlands") == microphone
    style.write_text('{"humour_style":"subtiel_warm"}')
    assert media_instructions(True, "Nederlands") == default
