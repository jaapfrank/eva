import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock

from eva.operations.wall_gemini import _listen, settings
from eva.operations.voice_speaker_routing import clear_live_speaker_match


def listen(*events):
    sent = []
    observed = []

    async def stream():
        for event in events:
            yield json.dumps(event)

    class Socket:
        def __aiter__(self):
            return stream()

        async def send(self, raw):
            sent.append(json.loads(raw))

        async def send_json(self, obj):
            observed.append(obj)

    asyncio.run(_listen(Socket(), Socket(), lambda: None))
    return observed, sent


def content(**fields):
    return {"serverContent": fields}


def test_delegation_waits_for_correction_and_never_uses_tool_arguments():
    messages, sent = listen(
        content(inputTranscription={"text": "Zet aan"}),
        {"toolCall": {"functionCalls": [{"name": "eva_core", "args": {"action": "wrong"}, "id": "test"}]}},
        content(inputTranscription={"text": ", nee toch niet."}),
        content(turnComplete=True),
    )
    assert [m["type"] for m in messages] == ["input", "input", "final", "end"]
    assert messages[-2]["text"] == "Zet aan, nee toch niet."
    assert messages[-2]["handoff"] is True
    assert "wrong" not in repr(sent)
    assert "wrong" not in repr(messages)


def test_early_pcm_and_interrupted_input():
    raw = bytes(9600)
    pcm = {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(raw).decode()}}
    messages, _ = listen(
        content(inputTranscription={"text": "vervallen"}), content(interrupted=True),
        content(modelTurn={"parts": [pcm]}), content(inputTranscription={"text": "vervolg"}),
        content(turnComplete=True),
    )
    assert [m["type"] for m in messages] == ["input", "reset", "input", "pcm", "final", "end"]
    assert messages[-2]["text"] == "vervolg" and not messages[-2]["handoff"]
    assert all(len(b) <= 5120 for b in messages[3]["blocks"])
    assert b"".join(base64.b64decode(b) for b in messages[3]["blocks"]) == raw


def test_output_reader_has_no_access_to_input_or_tools():
    reader = settings("nl-NL")
    assert "tools" not in reader and "inputAudioTranscription" not in reader
    chat = settings("nl-NL", dialogue="test")
    tools = chat["tools"][0]["functionDeclarations"]
    assert [t["name"] for t in tools] == ["eva_core"]
    assert chat["generationConfig"] == reader["generationConfig"]
    assert chat["generationConfig"]["speechConfig"]["languageCode"] == "nl-NL"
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
