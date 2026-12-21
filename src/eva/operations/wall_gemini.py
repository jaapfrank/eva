"""Gemini transport for the existing paired wall. All authority stays on the microphone lease."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from eva.adapters.connectors.appliance_gemini_live_ws import live_media
from eva.operations.voice_core_session import live_choice, media_instructions, microphone, voice_surface

MODEL = "gemini-live-1"
# Only the microphone-free Core script renderer uses BidiGenerateContent.
# Retain its existing model and quota, separate from the live microphone.
READER_MODEL = "gemini-3.8-live"
VOICE = "Aoede"


def settings(locale: str, *, voice: str = VOICE) -> dict:
    from eva.operations.appliance_realtime_voice import resolve_language_profile
    language = resolve_language_profile(locale)
    setup = {
        "model": "models/" + READER_MODEL,
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
            "languageCode": language.code, "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}},
        "systemInstruction": {"parts": [{"text": media_instructions(True, language.native_name)}]},
    }
    return setup


def _packets(content: dict):
    for part in content.get("modelTurn", {}).get("parts", []):
        block = part.get("inlineData", {})
        if block.get("data") and block.get("mimeType", "").startswith("audio/pcm"):
            data = base64.b64decode(block["data"], validate=True)
            if len(data) % 2:
                raise ValueError("Invalid PCM")
            for offset in range(0, len(data), 3840):
                yield base64.b64encode(data[offset:offset+3840]).decode("ascii")


async def render(service, output, call, language: str, voice: str) -> None:
    """Read only the single script released by display_stream, outside public chat history."""
    key = service._find_realtime_api_key("gemini")
    output.check(service, call)
    async with live_media(key, settings(language, voice=voice)) as socket:
        async with asyncio.timeout(22):
            while not output.submitted.is_set():
                output.check(service, call)
                await asyncio.sleep(.02)
        output.check(service, call)
        await socket.send(json.dumps({"clientContent": {"turns": [{"role": "user",
            "parts": [{"text": output.text}]}], "turnComplete": True}}))
        output.text = ""
        heard = False
        async with asyncio.timeout(61):
            while True:
                output.check(service, call)
                content = json.loads(await asyncio.wait_for(socket.recv(), 6)).get("serverContent", {})
                for packet in _packets(content):
                    output.check(service, call)
                    output.packets.put(packet, timeout=1)
                    heard = True
                if content.get("turnComplete"):
                    if not heard:
                        raise ValueError("Silent reader")
                    output.packets.put(None, timeout=1)
                    return


def negotiate(service: Any, payload: Mapping[str, Any], state: Mapping[str, Any], voice: str) -> dict[str, Any]:
    """One direct audio peer, scoped to the same microphone lease as ChatGPT."""
    import re
    from eva.adapters.connectors.appliance_gemini_live_ws import answer_offer
    from eva.operations.appliance_realtime_voice import _snapshot_language, live_dialogue
    client_id = str(payload.get("client_id") or "")
    if not re.fullmatch(r"(?:display|pocket)_[a-zA-Z0-9_-]{1,56}", client_id):
        raise ValueError("Ongeldig scherm.")
    key = service._find_realtime_api_key("gemini")
    if not key:
        raise ValueError("De Gemini-sleutel is niet actief in de kluis.")
    wall = payload.get("bind_speaker_turn") is True
    surface = voice_surface(state, display=wall and payload.get("display_audio") is True, wall=wall)
    profile = state.get("profile") or {}
    lang = _snapshot_language({"household": {"language": profile.get("language") or "nl-NL"}})
    cue = live_dialogue(lang.native_name, surface)[1]
    config = {
        "model": MODEL, "store": False,
        "system_instruction": cue + " Gebruik eva_core voor elke delegatie. Blijf dan stil, ook na het toolresultaat.",
        "generation_config": {"thinking_level": "minimal", "speech_config": [{"voice": voice, "language": lang.code}]},
        "tools": [{"type": "function", "name": "eva_core",
                   "description": "Draag de huidige vraag stil over aan Eva Core.",
                   "parameters": {"type": "object", "properties": {}}}],
    }
    start = time.monotonic()
    answer = answer_offer(key, config, payload["offer_sdp"])
    selected = live_choice(service._load_state())
    if (selected["model"], selected["voice"]) != (MODEL, voice):
        raise ValueError("Het spraakmodel is gewijzigd. Open een nieuw gesprek.")
    hub = service._realtime_hub
    sid = "rt_gem_" + uuid4().hex
    lease = hub._register_media(sid, None, client_id, "input")
    try:
        lease.update(session_id=sid)
        _, turns = microphone(hub, lease)
        turns.bind_speaker_turn = turns.server_audio = turns.server_pcm = True
        turns.gemini_language, turns.gemini_voice = lang.code, voice
        turns.surface, turns.zone = surface, profile.get("time_zone")
        service._record_active_voice_client(client_id)
        print(f"Eva wall Gemini ready WebRTC ms={round((time.monotonic()-start)*1000)}", flush=True)
        return {**lease, "answer_sdp": answer, "model": MODEL, "voice": voice, "backend": "gemini_webrtc",
                "protocol": "gemini_live", "direct_dialogue": True, "display_audio": True, "display_pcm": True}
    except Exception:
        hub.stop_session(sid)
        raise
