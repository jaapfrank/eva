"""Telegram transport. Load aiogram only when a caller opens a session."""
from __future__ import annotations

import asyncio
import json
import socket
import sys
from typing import Any

from aiohttp import ClientError, ClientTimeout
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods import SendDocument, SendPhoto
from aiogram.types import BufferedInputFile

from eva.application.telegram_ingress import TelegramProviderRateLimited


class _EvaAiogramSession(AiohttpSession):
    """Bounded aiogram aiohttp session preserving Eva's strict receipt checks."""

    def __init__(self, *, api_base_url: str, timeout_seconds: float) -> None:
        super().__init__(
            api=TelegramAPIServer.from_base(api_base_url.rstrip("/")),
            timeout=timeout_seconds,
        )
        # Keep the existing IPv4 route and retire sockets after short idle periods.
        self._connector_init.update(
            {
                "family": socket.AF_INET,
                "keepalive_timeout": 15.0,
                **({"enable_cleanup_closed": True} if sys.version_info < (3, 12, 7) else {}),
            }
        )

    async def call_raw(
        self,
        bot: Bot,
        method_name: str,
        payload: dict[str, object],
        *,
        timeout_seconds: float,
        maximum_response_bytes: int = 1_048_576,
        document: tuple[str, bytes] | None = None,
        photo: tuple[str, bytes] | None = None,
    ) -> object:
        session = await self.create_session()
        url = self.api.api_url(token=bot.token, method=method_name)
        req_timeout = ClientTimeout(total=timeout_seconds)
        if photo is not None:
            filename, content = photo
            if method_name != "sendPhoto" or not content or len(content) > 5_242_880:
                raise ValueError("Telegram photo upload is invalid")
            reply_params = payload.get("reply_parameters")
            photo_method = SendPhoto(
                chat_id=str(payload["chat_id"]),
                photo=BufferedInputFile(content, filename=filename or "camera.jpg"),
                caption=str(payload["caption"])[:1024] if payload.get("caption") else None,
                reply_parameters=reply_params,  # type: ignore[arg-type]
            )
            post_kwargs: dict[str, Any] = {
                "data": self.build_form_data(bot=bot, method=photo_method),
                "timeout": req_timeout,
            }
        elif document is not None:
            filename, content = document
            if (
                method_name != "sendDocument"
                or filename != "eva-volledig-resultaat.md"
                or len(content) > 65_536
            ):
                raise ValueError("Telegram document upload is invalid")
            reply_params = payload.get("reply_parameters")
            doc_method = SendDocument(
                chat_id=str(payload["chat_id"]),
                document=BufferedInputFile(content, filename=filename),
                caption=str(payload["caption"]) if payload.get("caption") is not None else None,
                disable_notification=(
                    bool(payload["disable_notification"])
                    if "disable_notification" in payload
                    else None
                ),
                reply_parameters=reply_params,  # type: ignore[arg-type]
            )
            post_kwargs = {
                "data": self.build_form_data(bot=bot, method=doc_method),
                "timeout": req_timeout,
            }
        else:
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            post_kwargs = {
                "data": encoded,
                "headers": {"Content-Type": "application/json"},
                "timeout": req_timeout,
            }

        attempts = 2 if method_name == "getUpdates" and document is None else 1
        status = 0
        raw = b""
        for attempt in range(attempts):
            try:
                async with session.post(url, allow_redirects=False, **post_kwargs) as resp:
                    status = resp.status
                    if 300 <= status < 400:
                        raise RuntimeError(f"Telegram {method_name} redirect refused")
                    # read(n) may return just the first TCP segment. Stop at
                    # the original bound even for a chunked, untrusted response.
                    try:
                        raw = await resp.content.readexactly(maximum_response_bytes + 1)
                    except asyncio.IncompleteReadError as end:
                        raw = end.partial
                break
            except (TimeoutError, ClientError, ConnectionResetError, OSError) as exc:
                if attempt + 1 < attempts:
                    try:
                        await self.close()
                    except Exception:
                        pass
                    session = await self.create_session()
                    continue
                raise RuntimeError(f"Telegram {method_name} failed") from exc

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

    async def download_bounded(
        self,
        bot: Bot,
        file_path: str,
        *,
        timeout_seconds: float,
        maximum_bytes: int,
    ) -> bytes:
        session = await self.create_session()
        url = self.api.file_url(token=bot.token, path=file_path)
        try:
            async with session.get(url, timeout=ClientTimeout(total=timeout_seconds), allow_redirects=False) as resp:
                if resp.status != 200:
                    raise RuntimeError("Telegram document readback failed")
                raw = await resp.content.readexactly(maximum_bytes)
                if await resp.content.read(1):
                    raise RuntimeError("Telegram stored document size differs")
        except (TimeoutError, ClientError, asyncio.IncompleteReadError) as exc:
            raise RuntimeError("Telegram document readback failed") from exc
        if len(raw) != maximum_bytes:
            raise RuntimeError("Telegram stored document size differs")
        return raw
