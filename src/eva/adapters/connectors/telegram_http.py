"""Telegram JSON and bounded receipts, independent of the multipart and bot models."""
from __future__ import annotations

import asyncio
import json
import socket
import ssl
import sys
from typing import Any

import certifi
from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector

from eva.application.telegram_ingress import TelegramProviderRateLimited


class TelegramJsonSession:
    """Only the long poll owns a reusable session. Sends always use a fresh one."""

    def __init__(self, base: str, token: str) -> None:
        bot_id, _, secret = token.partition(":")
        if not bot_id.isdigit() or not secret or any(c.isspace() for c in token):
            raise ValueError("Invalid Telegram token")
        self._base = base.rstrip("/") + "/bot" + token + "/"
        self._session: ClientSession | None = None

    def _open(self) -> ClientSession:
        if self._session is None or self._session.closed:
            connector = TCPConnector(
                family=socket.AF_INET, keepalive_timeout=15, ttl_dns_cache=3600,
                enable_cleanup_closed=sys.version_info < (3, 12, 7),
                ssl=ssl.create_default_context(cafile=certifi.where()),
            )
            self._session = ClientSession(connector=connector)
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
            if self._base.startswith("https://"):
                await asyncio.sleep(.25)

    async def call(self, method: str, payload: dict[str, object], *, timeout_seconds: float,
                   maximum_response_bytes: int = 1_048_576) -> object:
        if not method.isascii() or not method.isalpha():
            raise ValueError("Invalid Telegram method")
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
        options = {"data": encoded, "headers": {"Content-Type": "application/json"},
                   "timeout": ClientTimeout(total=timeout_seconds)}
        for attempt in range(2):
            try:
                return await bounded_post(self._open(), self._base + method, method,
                                          options, maximum_response_bytes)
            except (TimeoutError, ClientError, OSError):
                if method != "getUpdates" or attempt:
                    raise RuntimeError(f"Telegram {method} failed") from None
                await self.close()
        raise RuntimeError("Telegram request failed")


async def bounded_post(session: ClientSession, url: str, method_name: str,
                       post_kwargs: dict[str, Any], maximum_response_bytes: int) -> object:
    async with session.post(url, allow_redirects=False, **post_kwargs) as resp:
        status = resp.status
        if 300 <= status < 400:
            raise RuntimeError(f"Telegram {method_name} redirect refused")
        # A partial TCP read must not be accepted as a complete response.
        try:
            raw = await resp.content.readexactly(maximum_response_bytes + 1)
        except asyncio.IncompleteReadError as end:
            raw = end.partial
    if len(raw) > maximum_response_bytes:
        raise RuntimeError(f"Telegram {method_name} receipt is too large")
    try:
        decoded = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Telegram {method_name} receipt is invalid") from exc
    if not isinstance(decoded, dict):
        raise RuntimeError(f"Telegram {method_name} receipt is invalid")
    if status >= 400 and decoded.get("ok") is True:
        raise RuntimeError(f"Telegram {method_name} HTTP error contradicts its receipt")
    if decoded.get("ok") is not True:
        parameters = decoded.get("parameters")
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if (
            status == 429 and decoded.get("ok") is False and "result" not in decoded
            and decoded.get("error_code") == 429
            and type(retry_after) is int
            and 1 <= retry_after <= 86_400
        ):
            raise TelegramProviderRateLimited(retry_after)
        raise RuntimeError(f"Telegram {method_name} was not accepted")
    return decoded.get("result")
