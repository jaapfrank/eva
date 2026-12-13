"""Paired wall socket. Rust owns media, the existing Codex hub owns auth and tools."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import secrets
import time
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from eva.operations.voice_speaker_routing import (
    bind_live_call_client, live_microphone_offer, record_live_speaker_match,
    start_async_speaker_probe,
)


def _negotiate(service: Any, offer: str, client: str) -> dict[str, Any]:
    if not live_microphone_offer(service, {"offer_sdp": offer, "for_live_call": True}):
        raise ValueError("no microphone")
    state = service._load_state()
    cfg = state.get("realtime_voice") or {}
    # A shared room starts with public context. Only an in-call speaker match
    # may admit a personal request through the existing delegation bridge.
    result = service._realtime_hub.negotiate_openai_or_codex_webrtc(
        offer_sdp=offer, model=cfg.get("model") or "gpt-realtime-2.1",
        voice=cfg.get("voice") or "juniper", openai_api_key=None,
        stage_snapshot={"household": {"guest_mode_active": True,
                        "language": (state.get("profile") or {}).get("language") or "nl-NL"}},
        codex_lease_path=service.runtime_root / "model-lease" / "auth.json",
        codex_fallback_auth_path=service.codex_auth_file, client_id=client,
    )
    bind_live_call_client(service, session_id=result["session_id"], client_id=client)
    return result


async def serve_wall_live(ws: WebSocket, service: Any, cookie_name: str) -> None:
    cookie = ws.cookies.get(cookie_name)
    host = ws.headers.get("host")
    scheme = "https" if ws.url.scheme == "wss" else "http"
    if (not host or ws.headers.get("origin") != f"{scheme}://{host}"
            or not service.client_permitted(ws.client.host if ws.client else None)
            or not service.is_paired_session(cookie)):
        await ws.close(code=1008)
        return
    await ws.accept()
    client = "wall_" + secrets.token_hex(12)
    start = time.monotonic()
    proc = None
    sid = None
    tasks = []
    try:
        binary = os.environ.get("EVA_WALL_RTC_BIN") or "/usr/local/bin/eva-edge-rs"
        proc = await asyncio.create_subprocess_exec(
            binary, "wall-rtc", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=200000, env={"PATH": "/usr/bin:/bin"})
        assert proc.stdout and proc.stdin
        reader, writer = proc.stdout, proc.stdin
        offer = json.loads(await asyncio.wait_for(reader.readline(), 5))["offer"]
        result = await asyncio.to_thread(_negotiate, service, offer, client)
        sid = result["session_id"]
        writer.write(base64.b64encode(result["answer_sdp"].encode()) + b"\n")
        await writer.drain()
        print(f"Eva wall-live negotiated_ms={round((time.monotonic()-start)*1000)}", flush=True)

        async def upstream():
            while True:
                block = await asyncio.wait_for(ws.receive_bytes(), 5)
                if not block or len(block) % 640 or len(block) > 640 * 20:
                    return
                for off in range(0, len(block), 640):
                    writer.write(base64.b64encode(block[off:off+640]) + b"\n")
                await writer.drain()

        async def downstream():
            while True:
                line = await asyncio.wait_for(reader.readline(), 45)
                if not line:
                    return
                data = json.loads(line)
                if "pcm" in data:
                    await ws.send_bytes(base64.b64decode(data["pcm"], validate=True))
                elif data.get("event") == "speaker.begin":
                    record_live_speaker_match(service, {"status": "unknown_voice"},
                                              client_id=client, started_at=time.monotonic())
                elif data.get("probe"):
                    start_async_speaker_probe(service, data["probe"], client_id=client)
                elif data.get("event") in {"session.closed", "error"}:
                    return
                else:
                    print(f"Eva wall-live event={data.get('event')} role={data.get('role')} "
                          f"elapsed_ms={round((time.monotonic()-start)*1000)}", flush=True)
                    await ws.send_json(data)

        async def valid():
            while time.monotonic()-start < 300 and service.is_paired_session(cookie):
                await asyncio.sleep(3)

        tasks = [asyncio.create_task(fn()) for fn in (upstream, downstream, valid)]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, TimeoutError, OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"Eva wall-live closed category={type(error).__name__}", flush=True)
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        if sid:
            await asyncio.to_thread(service.stop_realtime_voice_session, {"session_id": sid})
        with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
            await ws.close()
