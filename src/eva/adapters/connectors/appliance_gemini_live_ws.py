"""Gemini Live WebRTC negotiation and a separate output-only script reader."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

from websockets.asyncio.client import connect

_URL = ("wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")


class _Direct(connect):
    def process_redirect(self, exc):
        return exc


@asynccontextmanager
async def live_media(key: str, setup: dict):
    if not key:
        raise ValueError("Missing voice key")
    async with _Direct(_URL, additional_headers={"x-goog-api-key": key},
                       max_size=4194304, open_timeout=6, close_timeout=1) as socket:
        await socket.send(json.dumps({"setup": setup}))
        if "setupComplete" not in json.loads(await asyncio.wait_for(socket.recv(), 6)):
            raise ValueError("Live setup rejected")
        yield socket


def answer_offer(key: str, config: dict, offer: str) -> str:
    """Keep the key and interaction ID server-side. Only SDP returns to the paired client."""
    import re
    import httpx

    try:
        with httpx.Client(base_url="https://generativelanguage.googleapis.com/v1beta/",
                          headers={"x-goog-api-key": key}, follow_redirects=False, timeout=4) as api:
            created = api.post("interactions", json=config).raise_for_status().json()
            session = created["id"]
            if not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9_=-]{1,1024}", session):
                raise ValueError
            result = api.post(f"interactions/{session}:webrtc", json={"offer_sdp": offer})
            sdp = result.raise_for_status().json()["answer_sdp"]
            if not isinstance(sdp, str) or not sdp.startswith("v=0"):
                raise ValueError
            return sdp
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise RuntimeError("De limiet van Gemini Live is bereikt. Kies ChatGPT Realtime op het scherm.") from None
        raise RuntimeError("Gemini Live kon de spraakverbinding niet openen.") from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise RuntimeError("Gemini Live kon de spraakverbinding niet openen.") from None
