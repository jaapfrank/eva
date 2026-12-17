"""Wake detectors share a speaker check. A local hit is never proof of identity."""

from __future__ import annotations

import asyncio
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
    if mode not in ("capture-default", "capture-silent", "capture-default-worklet", "capture-silent-worklet"):
        return
    if "EvaUnifiDisplay/" not in request.headers.get("user-agent", ""):
        return
    # A previous page can report legacy capture once before it reloads.
    seen = getattr(request.app.state, "local_wake_seen", set())
    if mode not in seen:
        request.app.state.local_wake_seen = seen | {mode}
        print(f"Eva UniFi local wake {mode} ready with input", flush=True)


async def _read_local_wake(request: Request) -> tuple[str, str]:
    if not request.headers.get("origin") or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(403, "herkomst geweigerd")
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


def _review_exchange(service, body: dict) -> dict:
    """One bounded, read-only decision per completed turn of a live microphone session."""
    from eva.adapters.model.voice_closure import judge_exchange

    sid, cid, turn, user, reply, previous = (
        body.get(k) for k in ("session_id", "client_id", "turn", "user", "reply", "previous")
    )
    if (len(body) != 6 or not isinstance(sid, str) or not re.fullmatch(r"rt_cdx_[0-9a-f]{32}", sid)
            or not isinstance(cid, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", cid)
            or type(turn) is not int or not 1 <= turn <= 1000
            or not isinstance(user, str) or len(user) > 1600
            or not isinstance(reply, str) or not reply.strip() or len(reply) > 2400
            or previous not in ("unknown", "listen", "expect", "end")):
        raise HTTPException(400, "Ongeldige gespreksbeurt.")
    hub = service._realtime_hub

    def current():
        call = hub._codex_sessions.get(sid)
        if (call is None or call.client_id != cid or call.proc.poll() is not None
                or getattr(service, "_voice_call_client_bindings", {}).get(sid) != cid
                or time.monotonic() - call.created_at >= hub._SESSION_MAX_AGE_SECONDS):
            raise HTTPException(409, "Gesprek gesloten.")
        return call

    with hub._lock:
        call = current()
        now = time.monotonic()
        if (turn <= getattr(call, "closure_turn", 0)
                or now < getattr(call, "next_closure", 0)):
            return {"decision": "unknown"}
        call.closure_turn = turn
        call.next_closure = now + 1.5
    try:
        # Keep model imports and network waits off the WebRTC event loop.
        result = asyncio.run(judge_exchange(
            service.runtime_root / "model-lease" / "auth.json", user, reply, previous, service.codex_auth_file,
        ))
    except Exception:
        # No dialogue or provider errors in the log. Uncertainty cannot end a turn.
        print("Eva voice closure unavailable", flush=True)
        return {"decision": "unknown"}
    with hub._lock:
        if current() is not call or call.closure_turn != turn:
            return {"decision": "unknown"}
    return result


def install_wall_wake(app: FastAPI, service, require_session, same_origin, read_json, acall) -> None:
    @app.post("/internal/v1/appliance/living/realtime/closure")
    async def review_live_turn(request: Request) -> JSONResponse:
        require_session(request)
        same_origin(request)
        if not request.headers.get("origin") or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
            raise HTTPException(403, "herkomst geweigerd")
        return await acall(_review_exchange, service, await read_json(request, max_bytes=20000))

    @app.post("/internal/v1/appliance/living/wake-check")
    async def post_living_wake_check(request: Request) -> JSONResponse:
        require_session(request)
        same_origin(request)
        body = await read_json(request, max_bytes=360_000)
        return await acall(service.check_wake_audio, body)

    @app.post("/internal/v1/appliance/living/local-wake")
    async def post_living_local_wake(request: Request) -> JSONResponse:
        require_session(request)
        same_origin(request)
        client, pcm = await _read_local_wake(request)
        return await acall(service.start_wake_handoff, pcm, client_id=client)
