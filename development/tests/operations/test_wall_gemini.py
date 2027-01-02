from types import SimpleNamespace
from unittest.mock import Mock, patch

from eva.operations.voice_core_session import live_choice
from eva.operations.wall_gemini import MODEL, negotiate, settings
from eva.operations.voice_speaker_routing import clear_live_speaker_match


def test_microphone_and_setup_use_the_same_model_catalog_and_voice_defaults():
    from eva.application.task_runtime import engine
    from eva.operations.appliance_realtime_voice import REALTIME_MODEL_CATALOG, VALID_REALTIME_MODELS

    for spec in REALTIME_MODEL_CATALOG:
        for voice in (*spec["voices"], "unknown"):
            config = {"model": spec["model_id"], "voice": voice}
            saved, _ = engine().setup_realtime(config, None, VALID_REALTIME_MODELS)
            actual = live_choice({"realtime_voice": config})
            assert actual["model"] == saved["model"]
            assert actual["voice"] == saved["voice"]
            assert actual["models"] == list(REALTIME_MODEL_CATALOG)
            assert actual["voices"] == spec["voices"] and actual["voices"] is not spec["voices"]
    assert live_choice({"realtime_voice": {"model": "retired"}}) == live_choice({})


def test_webrtc_keeps_personality_voice_and_lease_but_exposes_no_key_or_tool_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-style.json").write_text('{"humour_style":"droog_gevat"}', encoding="utf-8")
    service = Mock()
    state = {"realtime_voice": {"model": "gemini-3.8-live", "voice": "Kore"}}
    state["profile"] = {"language": "nl-NL", "owner_name": "PrivateMarker"}
    choice = live_choice(state)
    assert choice["model"] == MODEL and choice["transport"] == "webrtc"
    service._load_state.return_value = state
    service._find_realtime_api_key.return_value = "fixture"
    service._realtime_hub._register_media.return_value = {"media": "input", "turn_token": "lease"}
    payload = {"client_id": "display_test", "offer_sdp": "offer", "bind_speaker_turn": True, "display_audio": True}
    turns = SimpleNamespace()
    with patch("eva.operations.wall_gemini.microphone", return_value=(None, turns)), \
            patch("eva.adapters.connectors.appliance_gemini_live_ws.answer_offer", return_value="answer") as send:
        result = negotiate(service, payload, state, choice["voice"])
    key, config, offer = send.call_args.args
    assert (key, offer) == ("fixture", "offer")
    assert config["store"] is False and "sarcasme op de inhoud" in config["system_instruction"]
    prompt = config["system_instruction"]
    assert "Je bent Eva" in prompt and "Spreek Nederlands" in prompt
    assert "de kern de huidige stem controleren" in prompt and "PrivateMarker" not in repr(config)
    assert [tool["name"] for tool in config["tools"]] == ["eva_core"]
    assert config["generation_config"]["speech_config"] == [{"voice": "Kore", "language": "nl-NL"}]
    assert config["tools"][0]["parameters"]["properties"] == {}
    assert result["turn_token"] == "lease" and result["answer_sdp"] == "answer"
    assert turns.bind_speaker_turn and turns.gemini_voice == "Kore"
    assert "fixture" not in repr(result)


def test_output_reader_has_no_access_to_input_or_tools():
    reader = settings("nl-NL")
    assert reader["model"] == "models/gemini-3.8-live"
    assert "tools" not in reader and "inputAudioTranscription" not in reader
    assert reader["generationConfig"]["speechConfig"]["languageCode"] == "nl-NL"
    assert settings("fr-FR")["generationConfig"]["speechConfig"]["languageCode"] == "fr-FR"


def test_delayed_second_close_leaves_new_speaker_alone():
    match = Mock()
    service = SimpleNamespace(_voice_call_client_bindings={"new": "display_test"},
                              _latest_live_speaker_match=match)
    clear_live_speaker_match(service, session_id="rt_gem_old")
    assert service._latest_live_speaker_match is match


def test_trial_key_never_enables_global_api_access():
    from eva.operations.voice_core_session import audio_key
    vault = Mock()
    vault.list_metadata.return_value = {"wall_gemini_trial": {}, "openai_realtime": {}, "gemini_live": {}}
    vault.use_secret_for_approved_device.side_effect = lambda **kwargs: kwargs["callback"]("", "fixture")
    service = Mock()
    service._integration_hub.return_value.vault = vault
    service._load_state.return_value = {"realtime_voice": {"allow_paid_audio_api": False}}
    assert audio_key(service, "openai") is None
    assert audio_key(service, "gemini") is None
    assert audio_key(service, "wall_trial") is None
    vault.use_secret_for_approved_device.assert_not_called()
    service._load_state.return_value["realtime_voice"]["allow_paid_audio_api"] = True
    assert audio_key(service, "wall_trial") is None
    assert audio_key(service, "gemini") == "fixture"
    assert vault.use_secret_for_approved_device.call_count == 1
    assert vault.use_secret_for_approved_device.call_args.kwargs["device_id"] == "gemini_live"


def test_gemini_quota_error_names_the_alternative_without_forwarding_provider_data():
    import httpx
    import pytest
    from eva.adapters.connectors.appliance_gemini_live_ws import answer_offer
    response = httpx.Response(429, request=httpx.Request("POST", "https://example.test/"), text="fixture")
    with patch("httpx.Client") as client, pytest.raises(RuntimeError, match="limiet.*ChatGPT") as exc:
        client.return_value.__enter__.return_value.post.return_value = response
        answer_offer("fixture", {}, "offer")
    assert "fixture" not in str(exc.value)
