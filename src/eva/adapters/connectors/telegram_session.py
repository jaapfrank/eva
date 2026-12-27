"""Telegram transport. Load aiogram only when a caller opens a session."""
from __future__ import annotations

import asyncio
import socket
import sys
from typing import Any

from aiohttp import ClientError, ClientTimeout
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods import SendDocument, SendPhoto
from aiogram.types import BufferedInputFile

from eva.adapters.connectors.telegram_http import bounded_post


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
            raise ValueError("Telegram upload missing")
        try:
            return await bounded_post(session, url, method_name, post_kwargs, maximum_response_bytes)
        except (TimeoutError, ClientError, OSError):
            raise RuntimeError(f"Telegram {method_name} failed") from None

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
