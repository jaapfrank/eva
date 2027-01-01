"""Wake detectors share a speaker check. A local hit is never proof of identity."""

from __future__ import annotations

import base64
import json
import re
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

# Mono 16 kHz signed PCM16 LE, 0.2–2 s. Bound the full JSON envelope even on chunked requests.
_MAX_PCM_BYTES = 64_000
_MAX_BODY = 4 * ((_MAX_PCM_BYTES + 2) // 3) + 256


def notice_local_wake(request: Request) -> None:
    """One bounded diagnostic per app boot, after pairing. Never used for access."""
    mode = request.headers.get("x-eva-wall-wake")
    if mode not in ("android-audiorecord", "capture-default", "capture-silent", "capture-default-worklet", "capture-silent-worklet"):
        return
    if "EvaUnifiDisplay/" not in request.headers.get("user-agent", ""):
        return
    engine = request.headers.get("x-eva-wall-voice")
    if engine in ("gemini", "chatgpt") and engine != getattr(request.app.state, "wall_engine", None):
        request.app.state.wall_engine = engine
        print(f"Eva UniFi voice selector visible={engine}", flush=True)
    opening = request.headers.get("x-eva-wall-input")
    now = time.monotonic()
    if opening in ("direct", "separate") and now >= getattr(request.app.state, "next_input_report", 0):
        request.app.state.next_input_report = now + 5
        print(f"Eva UniFi local wake new capture with input, available={opening}", flush=True)
    # A previous page can report legacy capture once before it reloads.
    seen = getattr(request.app.state, "local_wake_seen", set())
    if mode not in seen:
        request.app.state.local_wake_seen = seen | {mode}
        print(f"Eva UniFi local wake {mode} ready with input", flush=True)


def _require_wall_origin(request: Request) -> None:
    if not request.headers.get("origin") or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(403, "herkomst geweigerd")


async def _read_local_wake(request: Request) -> tuple[str, str]:
    _require_wall_origin(request)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "JSON vereist")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise HTTPException(413, "invoer te groot")
        body.extend(chunk)
    try:
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict) or data.keys() != {"client_id", "audio_pcm_b64"}:
            raise ValueError
        client, pcm = data["client_id"], data["audio_pcm_b64"]
        if not isinstance(client, str) or not re.fullmatch(r"display_[A-Za-z0-9._-]{1,56}", client):
            raise ValueError
        if not isinstance(pcm, str):
            raise ValueError
        size = len(base64.b64decode(pcm, validate=True))
        if not 6400 <= size <= _MAX_PCM_BYTES or size % 2:
            raise ValueError
    except (ValueError, RecursionError):
        raise HTTPException(400, "ongeldig wekwoordfragment") from None
    return client, pcm


def install_wall_wake(app: FastAPI, service, require_session, same_origin, read_json, acall) -> None:
    @app.post("/internal/v1/appliance/living/wake-check")
    async def post_living_wake_check(request: Request) -> JSONResponse:
        require_session(request)
        same_origin(request)
        body = await read_json(request, max_bytes=360_000)
        return await acall(service.check_wake_audio, body)

    @app.post("/internal/v1/appliance/living/realtime/standby")
    async def post_living_realtime_standby(request: Request) -> JSONResponse:
        require_session(request)
        same_origin(request)
        _require_wall_origin(request)
        return await acall(service.prepare_voice_standby)

    @app.post("/internal/v1/appliance/living/local-wake")
    async def post_living_local_wake(request: Request) -> JSONResponse:
        require_session(request)
        same_origin(request)
        client, pcm = await _read_local_wake(request)
        return await acall(service.start_wake_handoff, pcm, client_id=client)
