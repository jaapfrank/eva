"""Bounded Telegram Bot API adapter built on aiogram v3 for Eva."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import hashlib
import ipaddress
import json
import re
import socket
import sys
from threading import Lock
from typing import Any, Callable, Coroutine, Sequence, TypeVar
from urllib import error, request as urllib_request
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientTimeout
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramUnauthorizedError,
)
from aiogram.methods import SendDocument, SendPhoto
from aiogram.types import BufferedInputFile, User

from eva.application.free_will import ProactiveExpressionClaim
from eva.application.installer import (
    InstallerProviderProbeError,
    InstallerProviderProbeObservation,
)
from eva.application.memory_audience import (
    MemoryAudience,
    memory_audience_to_wire,
)
from eva.application.conversation_reply import ConversationReplyContext
from eva.adapters.connectors.printed_photo import MAX_BYTES, RETRY, printed_text, private_print
from eva.application.telegram_ingress import (
    safe_quotation,
    STOP_COMMANDS,
    TELEGRAM_MAXIMUM_TEXT_CHARACTERS,
    TelegramCoreReply,
    TelegramInboundMessage,
    TelegramProviderRateLimited,
)

_T = TypeVar("_T")
_PROBE_TOKEN_RE = re.compile(rb"[0-9]{6,12}:[A-Za-z0-9_-]{30,64}")


def _run_coro_sync(factory: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    """Execute an aiogram coroutine from synchronous code safely on any thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-aiogram-sync") as pool:
            return pool.submit(lambda: asyncio.run(factory())).result()
    return asyncio.run(factory())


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


class TelegramBotReadOnlyProbe:
    """Read-only Telegram ``getMe`` probe powered by ``aiogram.Bot``."""

    def __init__(
        self,
        *,
        api_base_url: str = "https://api.telegram.org",
        allow_insecure_loopback_test: bool = False,
    ) -> None:
        parsed = urlsplit(api_base_url)
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or parsed.hostname is None
        ):
            raise ValueError("Telegram verification origin is invalid")
        if parsed.scheme == "https":
            if parsed.hostname.casefold() != "api.telegram.org" or parsed.port not in {None, 443}:
                raise ValueError("Telegram verification origin is not official")
        elif parsed.scheme == "http" and allow_insecure_loopback_test:
            try:
                if not ipaddress.ip_address(parsed.hostname).is_loopback:
                    raise ValueError
            except ValueError as exc:
                raise ValueError("Telegram test verification origin must be loopback") from exc
        else:
            raise ValueError("Telegram verification origin must use HTTPS")
        self._api_base_url = api_base_url.rstrip("/")

    def read_only_probe(
        self, *, secret: memoryview, timeout_seconds: float
    ) -> InstallerProviderProbeObservation:
        user = self._fetch_me(secret=secret, timeout_seconds=timeout_seconds)
        username = getattr(user, "username", None)
        uid = getattr(user, "id", None)
        if (
            not isinstance(uid, int)
            or isinstance(uid, bool)
            or uid <= 0
            or getattr(user, "is_bot", None) is not True
            or not isinstance(username, str)
            or not username.strip()
            or len(username) > 64
        ):
            raise InstallerProviderProbeError("invalid_response")
        return InstallerProviderProbeObservation(
            check_id="telegram.get_me",
            outcome="ready",
            reason_code="verified",
        )

    def fetch_bot_username(self, token: str, *, timeout_seconds: float = 5.0) -> str:
        try:
            raw = token.strip().encode("ascii", errors="strict")
            user = self._fetch_me(secret=memoryview(raw), timeout_seconds=timeout_seconds)
        except (UnicodeEncodeError, InstallerProviderProbeError):
            return ""
        username = getattr(user, "username", None)
        return str(username).strip() if isinstance(username, str) else ""

    def _fetch_me(self, *, secret: memoryview, timeout_seconds: float) -> Any:
        token = bytes(secret)
        if _PROBE_TOKEN_RE.fullmatch(token) is None:
            raise InstallerProviderProbeError("unauthorized")
        try:
            token_text = token.decode("ascii", errors="strict")
        except UnicodeDecodeError:
            raise InstallerProviderProbeError("unauthorized") from None

        async def _go() -> Any:
            session = _EvaAiogramSession(
                api_base_url=self._api_base_url,
                timeout_seconds=timeout_seconds,
            )
            bot = Bot(token=token_text, session=session)
            try:
                http_sess = await session.create_session()
                url = session.api.api_url(token=bot.token, method="getMe")
                async with http_sess.post(
                    url,
                    data=b"{}",
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    timeout=ClientTimeout(total=timeout_seconds),
                ) as resp:
                    status = resp.status
                    ctype = resp.headers.get("Content-Type", "")
                    raw = await resp.content.read(16_385)
                if status in {401, 403, 404}:
                    raise InstallerProviderProbeError("unauthorized")
                if status != 200:
                    raise InstallerProviderProbeError("unreachable")
                if len(raw) > 16_384 or not ctype.casefold().startswith("application/json"):
                    raise InstallerProviderProbeError("invalid_response")
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict) or payload.get("ok") is not True:
                    if isinstance(payload, dict) and payload.get("error_code") in {401, 403}:
                        raise InstallerProviderProbeError("unauthorized")
                    raise InstallerProviderProbeError("invalid_response")
                if not isinstance(payload.get("result"), dict):
                    raise InstallerProviderProbeError("invalid_response")
                return User.model_validate(payload["result"], context={"bot": bot})
            except InstallerProviderProbeError:
                raise
            except (TelegramUnauthorizedError, TelegramForbiddenError, TelegramNotFound):
                raise InstallerProviderProbeError("unauthorized") from None
            except (UnicodeDecodeError, json.JSONDecodeError, ClientDecodeError, ValueError):
                raise InstallerProviderProbeError("invalid_response") from None
            except TelegramNetworkError as exc:
                if isinstance(getattr(exc, "original", None), TimeoutError):
                    raise InstallerProviderProbeError("timeout") from None
                raise InstallerProviderProbeError("unreachable") from None
            except TimeoutError:
                raise InstallerProviderProbeError("timeout") from None
            except (ClientError, OSError):
                raise InstallerProviderProbeError("unreachable") from None
            except TelegramAPIError:
                raise InstallerProviderProbeError("invalid_response") from None
            finally:
                await bot.session.close()

        return _run_coro_sync(_go)


def probe_telegram_bot_username(
    token: str,
    *,
    timeout_seconds: float = 5.0,
    api_base_url: str = "https://api.telegram.org",
) -> str:
    """Return ``@username`` (without ``@``) via ``aiogram.Bot`` ``getMe``, or ``""``."""
    return TelegramBotReadOnlyProbe(
        api_base_url=api_base_url,
        allow_insecure_loopback_test=api_base_url.startswith("http://127.0.0.1"),
    ).fetch_bot_username(token, timeout_seconds=timeout_seconds)


class TelegramProactiveDelivery:
    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str | None = None,
        recipient_resolver: Callable[[], str] | None = None,
        timeout_seconds: int = 10,
        api_base_url: str = "https://api.telegram.org",
    ) -> None:
        if ":" not in bot_token or any(character.isspace() for character in bot_token):
            raise ValueError("Telegram bot token is invalid")
        if chat_id is None and recipient_resolver is None:
            raise ValueError("Telegram proactive chat ID is invalid")
        if chat_id is not None:
            self._validate_private_chat(chat_id)
        if not 2 <= timeout_seconds <= 20:
            raise ValueError("Telegram proactive timeout is invalid")
        if not api_base_url.startswith(("http://", "https://")):
            raise ValueError("Telegram API URL is invalid")
        self._api = TelegramBotApiAdapter(
            bot_token=bot_token,
            timeout_seconds=timeout_seconds,
            api_base_url=api_base_url,
        )
        self._chat_id = chat_id
        self._recipient_resolver = recipient_resolver
        self._timeout = timeout_seconds

    @staticmethod
    def _validate_private_chat(chat_id: str | None) -> None:
        if (
            not isinstance(chat_id, str)
            or not chat_id.isascii()
            or not chat_id.isdigit()
            or len(chat_id) > 16
            or int(chat_id) < 1
            or str(int(chat_id)) != chat_id
        ):
            raise ValueError("Telegram proactive recipient must be a private user")

    def deliver(self, claim: ProactiveExpressionClaim) -> str:
        return self._deliver_text(claim.text, silent=claim.urgency < 3)

    def deliver_text(
        self,
        text: str,
        *,
        expected_chat_id: str,
        reply_to_message_id: int | None = None,
    ) -> str:
        self._validate_private_chat(expected_chat_id)
        return self._deliver_text(
            text,
            silent=True,
            expected_chat_id=expected_chat_id,
            reply_to_message_id=reply_to_message_id,
        )

    def _deliver_text(
        self,
        text: str,
        *,
        silent: bool,
        expected_chat_id: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> str:
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise ValueError("Telegram proactive text is invalid")
        chat_id = self._chat_id if self._recipient_resolver is None else self._recipient_resolver()
        self._validate_private_chat(chat_id)
        if self._chat_id is not None and self._chat_id != chat_id:
            raise RuntimeError("configured Telegram recipient differs from verified owner")
        if expected_chat_id is not None and expected_chat_id != chat_id:
            raise RuntimeError("saved Telegram destination differs from verified owner")
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "disable_notification": silent,
            "text": text,
        }
        if reply_to_message_id is not None:
            if type(reply_to_message_id) is not int or reply_to_message_id < 1:
                raise ValueError("Telegram reply message identity is invalid")
            payload["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": False,
            }
        result = self._api._call(
            "sendMessage",
            payload,
            timeout_seconds=self._timeout,
            maximum_response_bytes=65_536,
        )
        if not isinstance(result, dict):
            raise RuntimeError("Telegram proactive receipt does not prove the intended private delivery")
        message_id = result.get("message_id")
        chat = result.get("chat")
        if (
            type(message_id) is not int
            or message_id < 1
            or not isinstance(chat, dict)
            or type(chat.get("id")) is not int
            or str(chat["id"]) != chat_id
            or chat.get("type") != "private"
            or result.get("text") != text
        ):
            raise RuntimeError("Telegram proactive receipt does not prove the intended private delivery")
        if reply_to_message_id is not None:
            replied = result.get("reply_to_message")
            if (
                not isinstance(replied, dict)
                or type(replied.get("message_id")) is not int
                or replied["message_id"] != reply_to_message_id
            ):
                raise RuntimeError("Telegram receipt does not prove the original question binding")
        return f"telegram:{chat_id}:{message_id}"

    def deliver_document(
        self,
        text: str,
        *,
        expected_chat_id: str,
        reply_to_message_id: int,
    ) -> str:
        raw = text.encode("utf-8")
        if not text.strip() or len(raw) > 65_536:
            raise ValueError("Telegram saved document is invalid")
        self._validate_private_chat(expected_chat_id)
        chat_id = self._chat_id if self._recipient_resolver is None else self._recipient_resolver()
        self._validate_private_chat(chat_id)
        if chat_id != expected_chat_id or (self._chat_id is not None and self._chat_id != chat_id):
            raise RuntimeError("saved Telegram destination differs from verified owner")
        if type(reply_to_message_id) is not int or reply_to_message_id < 1:
            raise ValueError("Telegram reply message identity is invalid")
        filename = "eva-volledig-resultaat.md"
        caption = "Het volledige opgeslagen resultaat, inclusief bronnen."
        result = self._api._call(
            "sendDocument",
            {
                "chat_id": chat_id,
                "disable_notification": True,
                "caption": caption,
                "reply_parameters": {
                    "message_id": reply_to_message_id,
                    "allow_sending_without_reply": False,
                },
            },
            timeout_seconds=self._timeout,
            maximum_response_bytes=65_536,
            document=(filename, raw),
        )
        if not isinstance(result, dict):
            raise RuntimeError("Telegram document receipt is invalid")
        chat, document, replied = (result.get(key) for key in ("chat", "document", "reply_to_message"))
        message_id = result.get("message_id")
        if (
            type(message_id) is not int
            or message_id < 1
            or not isinstance(chat, dict)
            or type(chat.get("id")) is not int
            or str(chat["id"]) != chat_id
            or chat.get("type") != "private"
            or result.get("caption") != caption
            or not isinstance(replied, dict)
            or type(replied.get("message_id")) is not int
            or replied["message_id"] != reply_to_message_id
            or not isinstance(document, dict)
            or document.get("file_name") != filename
            or type(document.get("file_size")) is not int
            or document["file_size"] != len(raw)
            or not isinstance(document.get("file_id"), str)
            or not document["file_id"]
        ):
            raise RuntimeError("Telegram document receipt does not prove the original delivery")
        stored = self._api.download_document(document["file_id"], maximum_bytes=len(raw))
        if stored != raw:
            raise RuntimeError("Telegram document content differs from the saved result")
        return f"telegram:{chat_id}:{message_id}:sha256:{hashlib.sha256(stored).hexdigest()}"


def _direct_codex_source(message: dict) -> bool:
    """Check the raw Telegram envelope before forwarding and quotation details are discarded."""
    sender, chat = message["from"], message["chat"]
    if (chat.get("type") != "private" or sender.get("is_bot") is not False
            or sender["id"] <= 0 or chat["id"] != sender["id"]):
        return False
    # Only ordinary text metadata. Even a malformed or deliberately redacted
    # reply, a forwarded message, a bot, or media must never confer authority.
    if message.keys() - {"message_id", "date", "from", "chat", "text", "entities",
                         "message_thread_id", "is_topic_message", "has_protected_content",
                         "link_preview_options"}:
        return False
    entities = message.get("entities", [])
    return entities == [] or entities == [{"type": "bot_command", "offset": 0, "length": 6}]


def _private_quotation(message: dict, bot_id: str | None) -> ConversationReplyContext | None:
    """Read plain, same-dialogue replies only. A quote never provides an identity."""
    source = message.get("reply_to_message")
    if not isinstance(source, dict) or not isinstance(message.get("text"), str):
        return None
    chat, sender = message["chat"], message["from"]["id"]
    original, author = source.get("chat"), source.get("from")
    number, date, text = source.get("message_id"), source.get("date"), source.get("text")
    if (chat.get("type") != "private" or chat["id"] != sender or sender <= 0
            or not isinstance(original, dict) or original.get("type") != "private"
            or type(original.get("id")) is not int or original["id"] != sender
            or not isinstance(author, dict) or type(author.get("id")) is not int
            or not ((author.get("is_bot") is True and str(author["id"]) == bot_id)
                    or (author.get("is_bot") is False and author["id"] == sender))
            or type(number) is not int or not 0 < number < message["message_id"]
            or type(date) is not int or not 0 < date <= message["date"]
            or any(m.get(k) for m in (source, message) for k in (
                "forward_origin", "forward_from", "forward_date", "sender_chat", "via_bot", "external_reply"))):
        return None
    if source.get("photo"):
        if not author["is_bot"] or not bot_id or not isinstance(source["photo"], list) or message.get("quote"):
            return None
        from eva.operations.camera_photo_receipts import photo_reference
        text = photo_reference(source, bot_id)
    if not isinstance(text, str) or not text.strip() or len(text) > 4096 or not safe_quotation(text):
        return None
    quote = message.get("quote")
    if quote is not None and (not isinstance(quote, dict) or not isinstance(quote.get("text"), str)
                              or not quote["text"].strip() or quote["text"] not in text):
        return None
    try:
        # A manually selected passage is the only content requested.
        selected = quote["text"] if quote else None
        if author["is_bot"] and text.startswith("Somtoday  ·  "):
            # A normal reply never forwards a full school report. Only a
            # deliberate quotation from the non-results section is eligible.
            if not selected or selected not in text.partition("RESULTATEN PER VAK")[0]:
                return None
        if selected and not safe_quotation(selected):
            return None
        return ConversationReplyContext(f"telegram:{sender}:{number}", selected or text,
            datetime.fromtimestamp(date, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            selection=selected)
    except (ValueError, OverflowError, OSError):
        return None


class TelegramPollingSession:
    """One loop per ingress lifetime. Only getUpdates may share its connection."""

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-telegram-poll")
        self._lock = Lock()
        self._owner: TelegramBotApiAdapter | None = None
        self._runner: asyncio.Runner | None = None
        self._client: tuple[Bot, _EvaAiogramSession] | None = None
        self._closed = False
        self._active: asyncio.Task[Any] | None = None

    def fetch(self, owner: TelegramBotApiAdapter, payload: dict[str, object], timeout: float) -> object:
        with self._lock:
            if self._closed or (self._owner is not None and self._owner is not owner):
                raise RuntimeError("Telegram polling session unavailable")
            self._owner = owner
            request = self._pool.submit(self._fetch, owner, payload, timeout)
        result = request.result()
        with self._lock:
            if self._closed:
                raise RuntimeError("Telegram polling session closed")
        return result

    def _fetch(self, owner: TelegramBotApiAdapter, payload: dict[str, object], timeout: float) -> object:
        if self._runner is None:
            self._runner = asyncio.Runner()
        if self._client is None:
            self._client = owner.create_bot(timeout_seconds=timeout)
        return self._runner.run(self._updates(*self._client, payload, timeout))

    async def _updates(self, bot: Bot, session: _EvaAiogramSession,
                       payload: dict[str, object], timeout: float) -> object:
        with self._lock:
            if self._closed:
                raise RuntimeError("Telegram polling session closed")
            self._active = asyncio.current_task()
        try:
            return await session.call_raw(bot, "getUpdates", payload, timeout_seconds=timeout)
        except asyncio.CancelledError:
            raise RuntimeError("Telegram polling session closed") from None
        finally:
            with self._lock:
                self._active = None

    def _finish(self) -> None:
        if self._runner is not None:
            try:
                if self._client is not None:
                    self._runner.run(self._client[1].close())
            finally:
                self._runner.close()
                self._client = None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._active is not None:
                self._active.get_loop().call_soon_threadsafe(self._active.cancel)
        # The pending coroutine releases its task reference under the lock.
        try:
            self._pool.submit(self._finish).result()
        finally:
            self._pool.shutdown()
            self._owner = None


class TelegramBotApiAdapter:
    """``aiogram`` v3 Bot/Dispatcher adapter with bounded receipts and polling."""

    concurrent_reply_drafts = True

    def __init__(
        self,
        *,
        bot_token: str,
        timeout_seconds: int = 10,
        api_base_url: str = "https://api.telegram.org",
        allow_callbacks: bool = False,
        polling: TelegramPollingSession | None = None,
    ) -> None:
        if ":" not in bot_token or any(character.isspace() for character in bot_token):
            raise ValueError("Telegram bot token is invalid")
        if not 2 <= timeout_seconds <= 20:
            raise ValueError("Telegram timeout is invalid")
        if not api_base_url.startswith(("http://", "https://")):
            raise ValueError("Telegram API URL is invalid")
        self._bot_token = bot_token
        self._api_base_url = api_base_url.rstrip("/")
        self._base_url = f"{self._api_base_url}/bot{bot_token}"
        self._timeout = timeout_seconds
        self._allow_callbacks = bool(allow_callbacks)
        self._polling = polling
        self._dispatcher = Dispatcher()

    @property
    def bot_id(self) -> str:
        return self._bot_token.partition(":")[0]

    @property
    def dispatcher(self) -> Dispatcher:
        return self._dispatcher

    def create_bot(self, *, timeout_seconds: float | None = None) -> tuple[Bot, _EvaAiogramSession]:
        effective_timeout = float(self._timeout + 2 if timeout_seconds is None else timeout_seconds)
        session = _EvaAiogramSession(
            api_base_url=self._api_base_url,
            timeout_seconds=effective_timeout,
        )
        return Bot(token=self._bot_token, session=session), session

    async def _async_call(
        self,
        method: str,
        payload: dict[str, object],
        *,
        timeout_seconds: float | None = None,
        maximum_response_bytes: int = 1_048_576,
        document: tuple[str, bytes] | None = None,
        photo: tuple[str, bytes] | None = None,
    ) -> object:
        if type(maximum_response_bytes) is not int or not 1 <= maximum_response_bytes <= 1_048_576:
            raise ValueError("Telegram response bound is invalid")
        eff_timeout = float(self._timeout + 2 if timeout_seconds is None else timeout_seconds)
        bot, session = self.create_bot(timeout_seconds=eff_timeout)
        try:
            return await session.call_raw(
                bot,
                method,
                payload,
                timeout_seconds=eff_timeout,
                maximum_response_bytes=maximum_response_bytes,
                document=document,
                photo=photo,
            )
        finally:
            await bot.session.close()

    def _call(
        self,
        method: str,
        payload: dict[str, object],
        *,
        timeout_seconds: int | float | None = None,
        maximum_response_bytes: int = 1_048_576,
        document: tuple[str, bytes] | None = None,
        photo: tuple[str, bytes] | None = None,
    ) -> object:
        if type(maximum_response_bytes) is not int or not 1 <= maximum_response_bytes <= 1_048_576:
            raise ValueError("Telegram response bound is invalid")
        if document is not None:
            filename, content = document
            if (
                method != "sendDocument"
                or filename != "eva-volledig-resultaat.md"
                or len(content) > 65_536
            ):
                raise ValueError("Telegram document upload is invalid")
        if photo is not None:
            filename, content = photo
            if method != "sendPhoto" or not content or len(content) > 5_242_880:
                raise ValueError("Telegram photo upload is invalid")
        return _run_coro_sync(
            lambda: self._async_call(
                method,
                payload,
                timeout_seconds=timeout_seconds,
                maximum_response_bytes=maximum_response_bytes,
                document=document,
                photo=photo,
            )
        )

    def send_photo_bytes(
        self,
        chat_id: str,
        *,
        filename: str,
        raw_bytes: bytes,
        caption: str | None = None,
        reply_to_message_id: int | None = None,
        on_receipt: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        clean_chat = str(chat_id or "").strip()
        if not clean_chat or clean_chat.startswith("-") or not clean_chat.isdigit():
            raise ValueError("Telegram photo destination must be a verified private chat")
        payload: dict[str, object] = {"chat_id": clean_chat}
        if caption and caption.strip():
            payload["caption"] = caption.strip()[:1024]
        if isinstance(reply_to_message_id, int) and reply_to_message_id >= 1:
            payload["reply_parameters"] = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
        result = self._call(
            "sendPhoto",
            payload,
            timeout_seconds=max(10.0, float(self._timeout)),
            maximum_response_bytes=131_072,
            photo=(filename or "camera.jpg", raw_bytes),
        )
        if not isinstance(result, dict):
            raise RuntimeError("Telegram sendPhoto receipt is invalid")
        msg_id, chat = result.get("message_id"), result.get("chat")
        if type(msg_id) is not int or msg_id < 1 or not isinstance(chat, dict) or str(chat.get("id")) != clean_chat:
            raise RuntimeError("Telegram sendPhoto receipt does not match recipient")
        if on_receipt:
            on_receipt(result)
        return f"telegram:{clean_chat}:{msg_id}"

    def call_envelope(
        self,
        method: str,
        payload: dict[str, object],
        *,
        timeout_seconds: float = 6.0,
    ) -> dict[str, Any] | None:
        """Convenience wrapper returning ``{"ok": True, "result": ...}`` or ``None``."""
        try:
            res = self._call(
                method,
                payload,
                timeout_seconds=timeout_seconds,
                maximum_response_bytes=131_072,
            )
        except TelegramProviderRateLimited:
            if method in {"answerCallbackQuery", "editMessageReplyMarkup"}:
                raise
            return None
        except Exception:
            return None
        return {"ok": True, "result": res}

    def download_document(self, file_id: str, *, maximum_bytes: int) -> bytes:
        if not 1 <= maximum_bytes <= 65_536:
            raise ValueError("Telegram document readback bound is invalid")
        return self._download_exact(file_id, maximum_bytes)

    def read_print(self, message: TelegramInboundMessage) -> str:
        ref = message.print_photo
        if not ref or not ref[0] or not 1 <= ref[1] <= MAX_BYTES or message.chat_id != str(message.sender_id):
            return RETRY
        try:
            return printed_text(self._download_exact(*ref))
        except Exception:
            return RETRY

    def _download_exact(self, file_id: str, maximum_bytes: int) -> bytes:
        metadata = self._call("getFile", {"file_id": file_id}, maximum_response_bytes=8192)
        path = metadata.get("file_path") if isinstance(metadata, dict) else None
        if (
            not isinstance(metadata, dict)
            or metadata.get("file_id") != file_id
            or type(metadata.get("file_size")) is not int
            or metadata["file_size"] != maximum_bytes
            or not isinstance(path, str)
            or not re.fullmatch(r"[A-Za-z0-9_/-]+\.[A-Za-z0-9]+", path)
            or path.startswith("/")
            or ".." in path
        ):
            raise RuntimeError("Telegram stored document metadata is invalid")
        file_path = path

        async def _dl() -> bytes:
            bot, session = self.create_bot(timeout_seconds=float(self._timeout))
            try:
                return await session.download_bounded(
                    bot,
                    file_path,
                    timeout_seconds=float(self._timeout),
                    maximum_bytes=maximum_bytes,
                )
            finally:
                await bot.session.close()

        return _run_coro_sync(_dl)

    def poll(self, *, offset: int) -> tuple[TelegramInboundMessage, ...]:
        return self._poll_updates(offset=offset, wait_seconds=self._timeout)

    def poll_control(self, *, offset: int) -> tuple[TelegramInboundMessage, ...]:
        """Collect stop controls without keeping a completed turn in a long poll."""
        return self._poll_updates(offset=offset, wait_seconds=1)

    def send_inline_message(
        self,
        chat_id: str,
        text: str,
        *,
        buttons: Sequence[Sequence[dict[str, str]]],
        disable_notification: bool = True,
    ) -> str | None:
        """Send a private Telegram message with inline keyboard buttons and return verified receipt."""
        clean_chat = str(chat_id or "").strip()
        if not clean_chat or not (clean_chat.isascii() and clean_chat.isdigit() and int(clean_chat) > 0) or not text.strip():
            raise ValueError("Telegram inline message requires a positive private chat_id and text")
        keyboard = [
            [
                {"text": str(btn["text"])[:64], "callback_data": str(btn["callback_data"])[:64]}
                for btn in row
                if isinstance(btn, dict) and btn.get("text") and btn.get("callback_data")
            ]
            for row in buttons
        ]
        keyboard = [row for row in keyboard if row]
        payload: dict[str, object] = {
            "chat_id": clean_chat,
            "text": text[:TELEGRAM_MAXIMUM_TEXT_CHARACTERS],
            "disable_notification": bool(disable_notification),
        }
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        result = self._call("sendMessage", payload, maximum_response_bytes=65_536)
        if not isinstance(result, dict):
            return None
        msg_id = result.get("message_id")
        chat = result.get("chat")
        if (
            type(msg_id) is not int
            or msg_id < 1
            or not isinstance(chat, dict)
            or str(chat.get("id")) != clean_chat
            or chat.get("type") != "private"
        ):
            raise RuntimeError("Telegram sendMessage receipt does not match private recipient")
        return f"telegram:{clean_chat}:{msg_id}"

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> bool:
        clean_id = str(callback_query_id or "").strip()
        if not clean_id:
            return False
        payload: dict[str, object] = {"callback_query_id": clean_id}
        if text.strip():
            payload["text"] = text.strip()[:200]
        return self.call_envelope("answerCallbackQuery", payload, timeout_seconds=4.0) is not None

    def clear_inline_keyboard(self, chat_id: str, message_id: int) -> bool:
        clean_chat = str(chat_id or "").strip()
        if not clean_chat or message_id < 1:
            return False
        return (
            self.call_envelope(
                "editMessageReplyMarkup",
                {"chat_id": clean_chat, "message_id": int(message_id), "reply_markup": {"inline_keyboard": []}},
                timeout_seconds=4.0,
            )
            is not None
        )

    def _poll_updates(self, *, offset: int, wait_seconds: int) -> tuple[TelegramInboundMessage, ...]:
        if offset < 0:
            raise ValueError("Telegram polling offset is invalid")
        allowed = ["message", "callback_query"] if self._allow_callbacks else ["message"]
        payload: dict[str, object] = {
            "allowed_updates": allowed, "limit": 32, "offset": offset, "timeout": wait_seconds,
        }
        # The long poll can spend all of wait_seconds on Telegram's side.
        # Allow a connection margin without extending the stop control path.
        timeout = wait_seconds + (2 if wait_seconds == 1 else 5)
        result = (self._polling.fetch(self, payload, timeout) if self._polling is not None
                  else self._call("getUpdates", payload, timeout_seconds=timeout))
        return self._parse_updates(result, bot_id=self.bot_id)

    @staticmethod
    def _parse_updates(result: object, *, bot_id: str | None = None) -> tuple[TelegramInboundMessage, ...]:
        if not isinstance(result, list) or len(result) > 32:
            raise RuntimeError("Telegram getUpdates result is invalid")
        updates: list[TelegramInboundMessage] = []
        for item in result:
            if not isinstance(item, dict):
                raise RuntimeError("Telegram update is invalid")
            update_id = item.get("update_id")
            if not isinstance(update_id, int):
                raise RuntimeError("Telegram update identity is invalid")
            callback = item.get("callback_query")
            if isinstance(callback, dict):
                cb_id = callback.get("id")
                sender = callback.get("from")
                cb_msg = callback.get("message")
                cb_chat = cb_msg.get("chat") if isinstance(cb_msg, dict) else None
                cb_msg_id = cb_msg.get("message_id") if isinstance(cb_msg, dict) else None
                cb_date = cb_msg.get("date") if isinstance(cb_msg, dict) else None
                cb_data = callback.get("data")
                if not isinstance(cb_id, str) or not cb_id.strip():
                    raise RuntimeError("Telegram callback_query id is invalid")
                sender_id_val = sender.get("id") if isinstance(sender, dict) else None
                if type(sender_id_val) is not int or sender_id_val < 1:
                    sender_id_val = 1
                chat_id_val = (
                    cb_chat.get("id")
                    if isinstance(cb_chat, dict) and type(cb_chat.get("id")) is int
                    else 0  # Non-message/inline callback -> never matches private sender_id
                )
                msg_id_val = cb_msg_id if type(cb_msg_id) is int and cb_msg_id >= 1 else 1
                ts_sec = cb_date if type(cb_date) is int and cb_date >= 0 else int(datetime.now(tz=UTC).timestamp())
                updates.append(
                    TelegramInboundMessage(
                        update_id,
                        str(chat_id_val),
                        msg_id_val,
                        sender_id_val,
                        datetime.fromtimestamp(ts_sec, tz=UTC),
                        None,
                        callback_query_id=cb_id.strip(),
                        callback_data=cb_data[:256] if isinstance(cb_data, str) else None,
                    )
                )
                continue
            message = item.get("message")
            if not isinstance(message, dict):
                raise RuntimeError("Telegram update identity is invalid")
            chat = message.get("chat")
            sender = message.get("from")
            message_id = message.get("message_id")
            occurred_at = message.get("date")
            if (
                not isinstance(chat, dict)
                or not isinstance(sender, dict)
                or type(chat.get("id")) is not int
                or type(sender.get("id")) is not int
                or type(message_id) is not int
                or type(occurred_at) is not int
                or occurred_at < 0
            ):
                raise RuntimeError("Telegram message envelope is invalid")
            ref = private_print(message)
            text = message["caption"].strip() if ref else message.get("text")
            quote = _private_quotation(message, bot_id)
            if (isinstance(text, str) and not _direct_codex_source(message)
                    and (re.match(r"^\s*/codex(?:\s|@|$)", text, re.I) or
                         (quote is None and re.search(
                             r"\bcodex(?:sessies?|gesprek(?:ken)?|chats?|project(?:en)?)?\b", text, re.I)))):
                # Metadata lost on a forward must never turn it into a new owner instruction.
                # A retained quotation disqualifies a conversational turn at the tool boundary.
                text, quote = "/codex", None
            # If privacy checks removed the quote, remember only that this
            # control had a target. It must not turn into a general stop.
            unresolved_stop = (quote is None and isinstance(text, str)
                and text.strip().casefold() in STOP_COMMANDS
                and any(message.get(key) is not None for key in ("reply_to_message", "external_reply", "quote")))
            updates.append(
                TelegramInboundMessage(
                    update_id,
                    str(chat["id"]),
                    message_id,
                    sender["id"],
                    datetime.fromtimestamp(occurred_at, tz=UTC),
                    text if isinstance(text, str) else None,
                    reply_context=quote, print_photo=ref, unresolved_stop_target=unresolved_stop,
                )
            )
        return tuple(updates)

    def send_reply(self, message: TelegramInboundMessage, text: str) -> str:
        if not text.strip() or len(text) > TELEGRAM_MAXIMUM_TEXT_CHARACTERS:
            raise ValueError("Telegram reply text is invalid")
        result = self._call(
            "sendMessage",
            {
                "chat_id": message.chat_id,
                "reply_parameters": {
                    "message_id": message.message_id,
                    "allow_sending_without_reply": False,
                },
                "text": text,
                **({"link_preview_options": {"is_disabled": True}} if message.print_photo else {}),
            },
        )
        if not isinstance(result, dict):
            raise RuntimeError("Telegram sendMessage receipt does not prove the exact reply")
        message_id = result.get("message_id")
        chat = result.get("chat")
        original = result.get("reply_to_message")
        if (
            type(message_id) is not int
            or message_id < 1
            or not isinstance(chat, dict)
            or type(chat.get("id")) is not int
            or str(chat["id"]) != message.chat_id
            or chat.get("type")
            not in ({"group", "supergroup"} if message.chat_id.startswith("-") else {"private"})
            or not isinstance(original, dict)
            or type(original.get("message_id")) is not int
            or original["message_id"] != message.message_id
            or result.get("text") != text
        ):
            raise RuntimeError("Telegram sendMessage receipt does not prove the exact reply")
        return f"telegram:{message.chat_id}:{message_id}"

    def send_reply_draft(self, message: TelegramInboundMessage, text: str) -> None:
        if message.chat_id.startswith("-") or message.chat_id != str(message.sender_id):
            raise ValueError("Telegram reply drafts require a private user chat")
        if len(text) > TELEGRAM_MAXIMUM_TEXT_CHARACTERS:
            raise ValueError("Telegram reply draft text is invalid")
        digest = hashlib.sha256(f"{message.chat_id}:{message.message_id}".encode()).digest()
        draft_id = int.from_bytes(digest[:4], "big") & 0x7FFF_FFFF
        result = self._call(
            "sendMessageDraft",
            {
                "chat_id": int(message.chat_id),
                "draft_id": draft_id or 1,
                "text": text,
            },
            timeout_seconds=2,
        )
        if result is not True:
            raise RuntimeError("Telegram sendMessageDraft receipt is invalid")


class LivingCoreTurnHttpAdapter:
    def __init__(
        self,
        *,
        base_url: str,
        tenant_id: str,
        installation_id: str,
        timeout_seconds: int = 20,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("Living Core URL is invalid")
        if not tenant_id.strip() or not installation_id.strip():
            raise ValueError("Living Core conversation scope is invalid")
        if not 2 <= timeout_seconds <= 60:
            raise ValueError("Living Core conversation timeout is invalid")
        self._url = f"{base_url.rstrip('/')}/internal/v1/turns/respond"
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._timeout = timeout_seconds

    def respond(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
    ) -> TelegramCoreReply:
        payload, conversation_id, message_id = self._turn_request(
            message, principal_id=principal_id, audience=audience
        )
        request = urllib_request.Request(
            self._url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib_request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read(65_537)
        except (TimeoutError, error.URLError) as exc:
            raise RuntimeError("Living Core conversation request failed") from exc
        if len(raw) > 65_536:
            raise RuntimeError("Living Core conversation reply is too large")
        try:
            decoded = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Living Core conversation reply is invalid") from exc
        return self._telegram_reply(self._decode_reply(decoded, conversation_id, message_id))

    def stop_pending(
        self,
        message: TelegramInboundMessage,
        *,
        stop_message: TelegramInboundMessage,
        principal_id: str,
        audience: MemoryAudience,
    ) -> None:
        payload, conversation_id, _ = self._turn_request(
            message, principal_id=principal_id, audience=audience
        )
        if stop_message.chat_id != message.chat_id or stop_message.sender_id != message.sender_id:
            raise ValueError("stop sender differs")
        _, _, stop_id = self._turn_request(stop_message, principal_id=principal_id, audience=audience)
        decoded_payload = json.loads(payload)
        decoded_payload["stop_request_message_id"] = stop_id
        payload = json.dumps(decoded_payload).encode()
        request = urllib_request.Request(
            self._url.removesuffix("/respond") + "/stop",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib_request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read(2049)
            decoded = json.loads(raw)
            if (
                len(raw) > 2048
                or not isinstance(decoded, dict)
                or set(decoded)
                != {"contract", "conversation_id", "message_id", "stop_request_message_id"}
                or decoded["contract"] != "EvaTurnStop/v1"
                or decoded["conversation_id"] != conversation_id
                or decoded["stop_request_message_id"] != stop_id
                or not isinstance(decoded["message_id"], str)
                or not decoded["message_id"].startswith(conversation_id + ":")
                or len(decoded["message_id"]) > 240
            ):
                raise ValueError("stop receipt differs")
        except (TimeoutError, error.URLError, ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("Living Core stop was not confirmed") from exc

    def respond_stream(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
        on_delta: Callable[[str], None],
    ) -> TelegramCoreReply:
        payload, conversation_id, message_id = self._turn_request(
            message, principal_id=principal_id, audience=audience
        )
        request = urllib_request.Request(
            self._url,
            data=payload,
            headers={
                "Accept": "application/x-ndjson",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        final: TelegramCoreReply | None = None
        raw_visible = ""
        visible = ""
        total_bytes = 0
        event_count = 0
        try:
            with urllib_request.urlopen(request, timeout=self._timeout) as response:
                if response.headers.get_content_type() != "application/x-ndjson":
                    raise RuntimeError("Living Core conversation stream type differs")
                while raw := response.readline(65_537):
                    total_bytes += len(raw)
                    event_count += 1
                    if len(raw) > 65_536 or total_bytes > 131_072 or event_count > 1_024:
                        raise RuntimeError("Living Core conversation stream is too large")
                    try:
                        decoded = json.loads(raw)
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise RuntimeError("Living Core conversation stream is invalid") from exc
                    if not isinstance(decoded, dict):
                        raise RuntimeError("Living Core conversation stream is invalid")
                    contract = decoded.get("contract")
                    if contract == "EvaTextDelta/v1":
                        delta = decoded.get("text")
                        if (
                            set(decoded) != {"contract", "text"}
                            or not isinstance(delta, str)
                            or not delta
                            or final is not None
                        ):
                            raise RuntimeError("Living Core conversation delta is invalid")
                        raw_visible += delta
                        unbounded = raw_visible.strip()
                        telegram_text = (
                            unbounded[:-1]
                            if len(unbounded) == TELEGRAM_MAXIMUM_TEXT_CHARACTERS
                            else _fit_telegram_text(unbounded)
                        )
                        if not telegram_text.startswith(visible):
                            raise RuntimeError("Living Core conversation stream is not append-only")
                        safe_delta = telegram_text[len(visible) :]
                        if safe_delta:
                            on_delta(safe_delta)
                            visible = telegram_text
                    elif contract == "EvaInternalGroundedReply/v1":
                        if final is not None:
                            raise RuntimeError("Living Core conversation stream has two finals")
                        final = self._decode_reply(decoded, conversation_id, message_id)
                    elif contract == "EvaTextStreamError/v1":
                        raise RuntimeError("Living Core conversation stream failed")
                    else:
                        raise RuntimeError("Living Core conversation stream contract differs")
        except (TimeoutError, error.URLError) as exc:
            raise RuntimeError("Living Core conversation stream failed") from exc
        if final is None:
            raise RuntimeError("Living Core conversation stream has no final reply")
        telegram_final = self._telegram_reply(final)
        if raw_visible:
            raw_final = raw_visible.strip()
            expected = _fit_telegram_text(raw_final)
            if final.text != raw_final or not expected.startswith(visible):
                raise RuntimeError("Living Core conversation stream final differs")
            if telegram_final.text != expected:
                raise RuntimeError("Living Core Telegram rendering differs")
            final_delta = expected[len(visible) :]
            if final_delta:
                on_delta(final_delta)
        return telegram_final

    def _turn_request(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
    ) -> tuple[bytes, str, str]:
        if audience.principal_id != principal_id:
            raise ValueError("Telegram turn audience principal differs")
        if message.chat_id.startswith("-") != (audience.kind == "telegram_group"):
            raise ValueError("Telegram turn audience differs from chat")
        if audience.kind == "telegram_group" and audience.group_chat_id != message.chat_id:
            raise ValueError("Telegram group audience differs from chat")
        conversation_id = f"telegram:{message.chat_id}"
        message_id = f"telegram:{message.chat_id}:{message.message_id}"
        payload = json.dumps(
            {
                "audience": memory_audience_to_wire(audience),
                "conversation_id": conversation_id,
                "installation_id": self._installation_id,
                "message_id": message_id,
                "occurred_at": message.occurred_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "principal_id": principal_id,
                "tenant_id": self._tenant_id,
                "text": message.text,
                **({"reply_context": message.reply_context.to_wire()} if message.reply_context else {}),
            },
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return payload, conversation_id, message_id

    @staticmethod
    def _decode_reply(
        decoded: object, conversation_id: str, message_id: str
    ) -> TelegramCoreReply:
        if (
            not isinstance(decoded, dict)
            or decoded.get("contract") != "EvaInternalGroundedReply/v1"
            or decoded.get("conversation_id") != conversation_id
            or decoded.get("message_id") != message_id
            or not isinstance(decoded.get("text"), str)
            or not isinstance(decoded.get("text_sha256"), str)
        ):
            raise RuntimeError("Living Core conversation reply contract differs")
        text = decoded["text"]
        text_sha256 = decoded["text_sha256"]
        if (
            not text.strip()
            or text != text.strip()
            or hashlib.sha256(text.encode()).hexdigest() != text_sha256
        ):
            raise RuntimeError("Living Core conversation reply content differs")
        return TelegramCoreReply(conversation_id, message_id, text, text_sha256)

    @staticmethod
    def _telegram_reply(reply: TelegramCoreReply) -> TelegramCoreReply:
        text = _fit_telegram_text(reply.text)
        return TelegramCoreReply(
            reply.conversation_id,
            reply.message_id,
            text,
            hashlib.sha256(text.encode()).hexdigest(),
        )


def _fit_telegram_text(text: str) -> str:
    canonical = text.strip()
    if len(canonical) <= TELEGRAM_MAXIMUM_TEXT_CHARACTERS:
        return canonical
    return canonical[: TELEGRAM_MAXIMUM_TEXT_CHARACTERS - 1] + "…"


__all__ = [
    "TelegramPollingSession",
    "LivingCoreTurnHttpAdapter",
    "TelegramBotApiAdapter",
    "TelegramBotReadOnlyProbe",
    "TelegramProactiveDelivery",
    "probe_telegram_bot_username",
]
