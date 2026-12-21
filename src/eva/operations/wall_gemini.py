"""Gemini transport for the existing paired wall. All authority stays on the microphone lease."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from uuid import uuid4

from eva.adapters.connectors.appliance_gemini_live_ws import live_media
from eva.operations.voice_core_session import live_choice, media_instructions, microphone, voice_surface
from eva.operations.voice_speaker_routing import bind_live_call_client, require_live_microphone

MODEL = "gemini-3.8-live"
VOICE = "Aoede"


def settings(locale: str, *, dialogue: str = "", voice: str = VOICE) -> dict:
    from eva.operations.appliance_realtime_voice import resolve_language_profile
    language = resolve_language_profile(locale)
    setup = {
        "model": "models/" + MODEL,
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
            "languageCode": language.code, "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}},
        "systemInstruction": {"parts": [{"text": dialogue or media_instructions(True, language.native_name)}]},
    }
    if dialogue:
        setup.update({
            "inputAudioTranscription": {}, "outputAudioTranscription": {},
            "realtimeInputConfig": {"automaticActivityDetection": {"silenceDurationMs": 280}},
            # No arguments, device permissions or household data. A handoff is a
            # signal, never a request to execute model-produced commands.
            "tools": [{"functionDeclarations": [{"name": "eva_core", "behavior": "BLOCKING",
                       "description": "Draag de huidige vraag stil over aan Eva Core."}]}],
        })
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


async def _listen(upstream, client, check):
    """Carry one public reply OR a transcript handoff, never the provider's proposed action."""
    words = ""
    delegated = False
    pending: list[str] = []
    played = False
    turn = uuid4().hex
    async for raw in upstream:
        check()
        event = json.loads(raw)
        if "error" in event or "goAway" in event:
            return
        content = event.get("serverContent", {})
        if content.get("interrupted"):
            await client.send_json({"type": "reset"})
            words, delegated, played, turn = "", False, False, uuid4().hex
            pending.clear()
        piece = content.get("inputTranscription", {}).get("text", "")
        if piece:
            if len((words + piece).encode()) > 4096:
                raise ValueError("Transcript too long")
            words += piece
            await client.send_json({"type": "input", "id": turn, "text": piece})
        calls = event.get("toolCall", {}).get("functionCalls", [])
        if calls:
            delegated = True
            responses = [{"id": item["id"], "name": item["name"],
                          "response": {"result": "Overgedragen. Blijf stil."}} for item in calls]
            await upstream.send(json.dumps({"toolResponse": {"functionResponses": responses}}))
        if not delegated:
            pending.extend(_packets(content))
            if words.strip() and pending:
                await client.send_json({"type": "pcm", "id": turn, "blocks": pending.copy()})
                pending.clear()
                played = True
            if len(pending) > 40:
                raise ValueError("Missing transcript")
            caption = content.get("outputTranscription", {}).get("text", "")
            if caption and words.strip():
                await client.send_json({"type": "caption", "id": turn, "text": caption})
        if content.get("turnComplete"):
            if words.strip():
                await client.send_json({"type": "final", "id": turn, "text": words,
                                        "handoff": delegated or not played})
            await client.send_json({"type": "end", "id": turn})
            words, delegated, played, turn = "", False, False, uuid4().hex
            pending.clear()


async def _send(upstream, client, check):
    while True:
        frame = await client.receive_bytes()
        check()
        if not 640 <= len(frame) <= 1920 or len(frame) % 640:
            raise ValueError("Unexpected wall frame")
        await upstream.send(json.dumps({"realtimeInput": {"audio": {
            "mimeType": "audio/pcm;rate=16000", "data": base64.b64encode(frame).decode("ascii")}}}))


async def wall_live(service, client, client_id: str, permitted):
    from eva.operations.appliance_realtime_voice import _snapshot_language, live_dialogue
    state = await asyncio.to_thread(service._load_state)
    choice = live_choice(state)
    if choice["transport"] != "gemini_ws":
        await client.send_json({"type": "selection_changed"})
        return
    voice = choice["voice"]
    key = await asyncio.to_thread(service._find_realtime_api_key, "gemini")
    if not key:
        await client.send_json({"type": "unavailable"})
        return
    android = client.query_params.get("surface") == "android"
    surface = voice_surface(state, display=android, wall=True)
    lang = _snapshot_language({"household": {"language": (state.get("profile") or {}).get("language") or "nl-NL"}})
    cue = live_dialogue(lang.native_name, surface)[1] + " Gebruik eva_core voor elke delegatie."
    start = time.monotonic()
    hub = service._realtime_hub
    sid = "rt_gem_" + uuid4().hex
    async with live_media(key, settings(lang.code, dialogue=cue, voice=voice)) as upstream:
        if not permitted():
            return
        lease = hub._register_media(sid, None, client_id, "input")
        try:
            lease.update(session_id=sid)
            call, turns = microphone(hub, lease)
            turns.bind_speaker_turn = turns.server_audio = turns.server_pcm = True
            turns.gemini_language = lang.code
            turns.gemini_voice = voice
            turns.surface = surface
            turns.zone = (state.get("profile") or {}).get("time_zone")
            service._record_active_voice_client(client_id)
            bind_live_call_client(service, session_id=sid, client_id=client_id)
            checked = time.monotonic()
            def check():
                nonlocal checked
                require_live_microphone(service, call)
                if time.monotonic() - checked > 1:
                    if not permitted():
                        raise RuntimeError("Pairing ended")
                    checked = time.monotonic()
            await client.send_json({"type": "ready", "voice": voice, "model": MODEL, **lease, "backend": "gemini_live",
                                    "protocol": "gemini_live", "direct_dialogue": True,
                                    "display_audio": True, "display_pcm": True})
            print(f"Eva wall Gemini ready ms={round((time.monotonic()-start)*1000)}", flush=True)
            tasks = [asyncio.create_task(fn(upstream, client, check)) for fn in (_send, _listen)]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED, timeout=1200)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            service.stop_realtime_voice_session({"session_id": sid})
