"""An authenticated, non-redirecting Gemini Live connection for wall media."""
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
