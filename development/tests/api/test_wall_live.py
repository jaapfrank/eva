"""The Rust wall socket is private and has one bounded lifecycle per call."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from typing import cast

from fastapi import WebSocket, WebSocketDisconnect
import pytest

from eva.adapters.api.wall_live import serve_wall_live


def _socket():
    return SimpleNamespace(
        headers={"host": "eva.test", "origin": "https://eva.test"},
        url=SimpleNamespace(scheme="wss"), client=SimpleNamespace(host="127.0.0.1"),
        cookies={"pair": "ok"}, accept=AsyncMock(), close=AsyncMock(),
        send_json=AsyncMock(), send_bytes=AsyncMock(),
    )


@pytest.mark.parametrize("reason", ["cookie", "origin", "remote"])
def test_wall_peer_requires_local_paired_origin(reason):
    ws = _socket()
    svc = SimpleNamespace(client_permitted=lambda _: reason != "remote",
                          is_paired_session=lambda _: reason != "cookie")
    if reason == "origin":
        ws.headers["origin"] = "https://other.test"
    asyncio.run(serve_wall_live(cast(WebSocket, ws), svc, "pair"))
    ws.accept.assert_not_awaited()
    ws.close.assert_awaited_once_with(code=1008)


def test_closed_browser_cannot_leak_live_session(monkeypatch):
    from eva.adapters.api import wall_live

    async def run():
        ws = _socket()
        ws.receive_bytes = AsyncMock(side_effect=WebSocketDisconnect(1001))
        ws.close.side_effect = WebSocketDisconnect(1006)
        svc = SimpleNamespace(client_permitted=lambda _: True, is_paired_session=lambda _: True,
                              stop_realtime_voice_session=Mock())
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"offer":"fixture"}).encode() + b"\n")
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock())
        proc = SimpleNamespace(stdout=reader, stdin=writer, wait=AsyncMock(),
                               kill=Mock(), returncode=None)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
        monkeypatch.setattr(wall_live, "_negotiate", lambda *_: {"session_id":"one", "answer_sdp":"answer"})
        await serve_wall_live(cast(WebSocket, ws), svc, "pair")
        svc.stop_realtime_voice_session.assert_called_once_with({"session_id":"one"})
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()
        writer.write.assert_called_once_with(base64.b64encode(b"answer")+b"\n")

    asyncio.run(run())
