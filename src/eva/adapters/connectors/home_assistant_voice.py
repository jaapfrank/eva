"""Home Assistant as a speech media provider, never a conversation authority.

Only final STT text leaves this adapter. The authenticated voice session and
ordinary Eva conversation admission remain the caller's responsibility.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import httpx2 as httpx
from websockets.asyncio.client import connect

from eva.application.task_runtime import engine
from eva.application.voice import SpeechAudioChunk


class VoiceMediaError(RuntimeError):
    """A sanitized media failure, without credentials, frames or transcripts."""


class NoSpeechRecognized(VoiceMediaError):
    """The admitted STT provider finished without recognizing any words."""


@dataclass(frozen=True, slots=True)
class HomeAssistantVoiceQuery:
    """An admitted transport query; this does not authenticate its speaker."""

    query_id: str
    satellite: str
    occurred_at: datetime
    deadline: datetime


class HomeAssistantVoiceReplyGuard:
    """Invalidate unfinished replies on a device interrupt or newer query.

    One instance belongs to one authenticated HA WebSocket subscription. The
    listener must discard it on disconnect, including its query workers. The
    registry-derived mapping is satellite -> native interruption event entity.
    No client-supplied sender is turned into an Eva person or tool authority.

    Methods run synchronously on the listener's event loop. Before offering
    a result, the sender must check ``may_reply`` without yielding between
    that check and enqueuing the offer. This cannot retract an offer already
    accepted by HA and is not a receipt of acoustic silence or model stop.
    """

    def __init__(self, *, interruption_entities: dict[str, str],
                 connected_at: datetime, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._guard = engine().HaReplyGuard(interruption_entities, connected_at)

    def begin(self, event: dict, *, turn_started_at: datetime) -> HomeAssistantVoiceQuery:
        """Bind a query to its original, independently attested pipeline start.

        The listener must resolve this timestamp from the *same* HA pipeline,
        not from event publication time or the device's latest listening state.
        Without that binding it must not call this method. Duplicate IDs are
        refused within the voice delivery window; durable core idempotency is
        still required across connections and expired windows.
        """
        return self._guard.begin(event, turn_started_at, self._clock(), HomeAssistantVoiceQuery)

    def interrupt(self, event: dict) -> HomeAssistantVoiceQuery | None:
        """Return the invalidated query, ignoring restored or stale entity state."""
        return self._guard.interrupt(event, self._clock())

    def may_reply(self, query: HomeAssistantVoiceQuery) -> bool:
        return self._guard.may_reply(query, self._clock())

    def close(self) -> None:
        self._guard.close()


class HomeAssistantSpeechInput:
    """Stream mono signed 16-bit PCM to an explicitly selected STT-only run."""

    def __init__(self, *, base_url: str, token: str, pipeline_id: str,
                 timeout_seconds: float = 120, max_audio_bytes: int = 3_840_000,
                 expected_stt_engine: str | None = None,
                 expected_pipeline_language: str | None = None):
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("voice media endpoint is invalid")
        if not token or not pipeline_id or not 0 < timeout_seconds <= 300:
            raise ValueError("voice media configuration is incomplete")
        if type(max_audio_bytes) is not int or not 0 < max_audio_bytes <= 9_600_000:
            raise ValueError("voice media input bound is invalid")
        self._url = urlunsplit(("wss" if parsed.scheme == "https" else "ws",
                               parsed.netloc, parsed.path.rstrip("/") + "/api/websocket", "", ""))
        self._token = token
        self._pipeline = pipeline_id
        self._timeout = timeout_seconds
        self._max_audio_bytes = max_audio_bytes
        self._expected_stt_engine = expected_stt_engine
        self._expected_pipeline_language = expected_pipeline_language

    async def transcribe(
        self, chunks: AsyncIterable[bytes], *,
        on_speech_start: Callable[[], Awaitable[None]] | None = None,
        on_speech_end: Callable[[int], Awaitable[None]] | None = None,
    ) -> str:
        """Return final text only after successful STT and pipeline termination.

        Pipeline/provider failures discard partial results. Disconnect/cancel
        closes media transport and its producer; raw audio is never persisted.
        An optional server-owned callback observes the first HA VAD start,
        before final text. It is not evidence of physical speaker silence. An optional end callback
        receives HA's audio-relative boundary in milliseconds, before final text.
        With that callback, missing or invalid boundaries fail the run.
        """
        try:
            iterator = aiter(chunks)
            try:
                async with asyncio.timeout(self._timeout):
                    async with connect(self._url, open_timeout=10, close_timeout=2,
                                       max_size=65_536, proxy=None) as socket:
                        return await self._transcribe(
                            socket, iterator, on_speech_start=on_speech_start,
                            on_speech_end=on_speech_end)
            finally:
                close = getattr(iterator, "aclose", None)
                if close is not None:
                    await close()
        except asyncio.CancelledError:
            raise
        except VoiceMediaError:
            raise
        except Exception:
            raise VoiceMediaError("speech input failed") from None

    @staticmethod
    async def _message(socket) -> dict:
        raw = await socket.recv()
        if not isinstance(raw, str):
            raise VoiceMediaError("speech provider sent an invalid message")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise VoiceMediaError("speech provider sent an invalid message")
        return value

    async def _transcribe(
        self, socket, chunks: AsyncIterable[bytes], *,
        on_speech_start: Callable[[], Awaitable[None]] | None = None,
        on_speech_end: Callable[[int], Awaitable[None]] | None = None,
    ) -> str:
        if (await self._message(socket)).get("type") != "auth_required":
            raise VoiceMediaError("speech provider authentication failed")
        await socket.send(json.dumps({"type": "auth", "access_token": self._token}))
        if (await self._message(socket)).get("type") != "auth_ok":
            raise VoiceMediaError("speech provider authentication failed")
        await socket.send(json.dumps({"id": 1, "type": "assist_pipeline/run",
                                      "pipeline": self._pipeline, "start_stage": "stt",
                                      "end_stage": "stt", "input": {"sample_rate": 16000},
                                      "timeout": self._timeout}))
        sender = None
        run = engine().HaSpeechRun()
        try:
            while True:
                incoming = asyncio.create_task(self._message(socket))
                try:
                    if sender is not None and not sender.done():
                        done, _ = await asyncio.wait((incoming, sender),
                                                    return_when=asyncio.FIRST_COMPLETED)
                        if sender in done:
                            sender.result()  # Do not hide invalid PCM/producer errors.
                    elif sender is not None:
                        sender.result()
                    message = await incoming
                finally:
                    if not incoming.done():
                        incoming.cancel()
                    await asyncio.gather(incoming, return_exceptions=True)
                action, value = run.stt(self, message, on_speech_end is not None)
                if action == "send":
                    sender = asyncio.create_task(self._send_audio(socket, chunks, value))
                elif action == "start" and on_speech_start is not None:
                    await on_speech_start()
                elif action == "done":
                    return value
                elif action == "end" and on_speech_end is not None:
                    # HA has finished consuming this audio segment. Stop
                    # its sender before the owner's boundary callback ends
                    # the lease: an obsolete EOF write racing run-end or
                    # provider close must not invalidate valid final text.
                    # Producer errors that already occurred remain fatal.
                    if sender is not None:
                        if not sender.done():
                            sender.cancel()
                        results = await asyncio.gather(sender, return_exceptions=True)
                        if any(isinstance(result, BaseException)
                               and not isinstance(result, asyncio.CancelledError)
                               for result in results):
                            raise VoiceMediaError("speech input producer failed") from None
                        sender = None
                    await on_speech_end(value)
        finally:
            if sender is not None:
                if not sender.done():
                    sender.cancel()
                results = await asyncio.gather(sender, return_exceptions=True)
                if any(isinstance(result, BaseException)
                       and not isinstance(result, asyncio.CancelledError) for result in results):
                    raise VoiceMediaError("speech input producer failed") from None

    async def _send_audio(self, socket, chunks: AsyncIterable[bytes], handler: int) -> None:
        total = 0
        async for chunk in chunks:
            if (not isinstance(chunk, bytes) or not chunk or len(chunk) % 2
                    or len(chunk) > 65_536):
                raise VoiceMediaError("speech input PCM chunk is invalid")
            total += len(chunk)
            if total > self._max_audio_bytes:
                raise VoiceMediaError("speech input exceeds its session bound")
            await socket.send(bytes([handler]) + chunk)
        if not total:
            raise VoiceMediaError("speech input is empty")
        await socket.send(bytes([handler]))


class HomeAssistantSpeechOutput(HomeAssistantSpeechInput):
    """Request TTS alone and relay the returned audio in bounded chunks.

    HA may prepare the entire synthesis before returning its audio URL. This
    interface streams retrieval, not a claim of incremental provider synthesis.
    """

    def __init__(self, *, tts_engine: str | None = None,
                 tts_language: str | None = None, tts_voice: str | None = None,
                 audio_chunk_bytes: int = 16_384, **kwargs):
        super().__init__(**kwargs)
        if (tts_engine is None) != (tts_language is None):
            raise ValueError("speech output engine and language must be configured together")
        if tts_engine is not None and (not tts_engine.strip() or not tts_language.strip()):
            raise ValueError("speech output engine and language cannot be empty")
        self._tts_engine = tts_engine
        self._tts_language = tts_language
        if tts_voice is not None and (tts_engine is None or not isinstance(tts_voice, str)
                                      or not tts_voice.strip() or len(tts_voice) > 120):
            raise ValueError("speech output voice is invalid")
        if not isinstance(audio_chunk_bytes, int) or not 1024 <= audio_chunk_bytes <= 16_384:
            raise ValueError("speech output chunk size is invalid")
        self._tts_voice = tts_voice
        self._audio_chunk_bytes = audio_chunk_bytes

    async def synthesize(self, text: str) -> AsyncIterator[SpeechAudioChunk]:
        if not isinstance(text, str) or not text.strip() or len(text) > 16_384:
            raise ValueError("speech output text is invalid")
        queue: asyncio.Queue[SpeechAudioChunk | VoiceMediaError | None] = asyncio.Queue(maxsize=1)
        producer = asyncio.create_task(self._produce_speech(text, queue))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    return
                if isinstance(item, VoiceMediaError):
                    raise item
                yield item
        finally:
            if not producer.done():
                producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    async def _produce_speech(
        self, text: str, queue: asyncio.Queue[SpeechAudioChunk | VoiceMediaError | None],
    ) -> None:
        # One task owns timeout and transport throughout. No timeout scope
        # crosses a consumer yield, even with a different task per anext().
        try:
            async with asyncio.timeout(self._timeout):
                path = mime_type = None
                if self._tts_engine is None:
                    async with connect(self._url, open_timeout=10, close_timeout=2,
                                       max_size=65_536, proxy=None) as socket:
                        path, mime_type = await self._prepare_speech(socket, text)
                parsed = urlsplit(self._url)
                origin = urlunsplit(("https" if parsed.scheme == "wss" else "http",
                                    parsed.netloc, "", "", ""))
                async with httpx.AsyncClient(follow_redirects=False, trust_env=False,
                                             timeout=10) as client:
                    if self._tts_engine is not None:
                        path = await self._prepare_direct_speech(client, origin, text)
                    async with client.stream("GET", origin + path,
                                             headers={"Authorization": "Bearer " + self._token}) as response:
                        actual_type = response.headers.get("content-type", "").split(";", 1)[0].strip()
                        if (response.status_code != 200
                                or actual_type not in {"audio/mpeg", "audio/wav", "audio/ogg", "audio/flac"}
                                or (mime_type is not None and actual_type != mime_type)):
                            raise VoiceMediaError("speech output retrieval failed")
                        mime_type = actual_type
                        total = 0
                        async for chunk in response.aiter_bytes(chunk_size=self._audio_chunk_bytes):
                            total += len(chunk)
                            if total > 20_000_000:
                                raise VoiceMediaError("speech output exceeds its session bound")
                            if chunk:
                                await queue.put(SpeechAudioChunk(chunk, mime_type))
                        if total == 0:
                            raise VoiceMediaError("speech output is empty")
        except asyncio.CancelledError:
            raise
        except VoiceMediaError as error:
            await queue.put(error)
            return
        except Exception:
            await queue.put(VoiceMediaError("speech output failed"))
            return
        await queue.put(None)

    async def _prepare_direct_speech(self, client, origin: str, text: str) -> str:
        # The engine is selected in the request itself; no mutable pipeline
        # can redirect this text. HA's disk cache is explicitly disabled.
        async with client.stream(
            "POST", origin + "/api/tts_get_url",
            headers={"Authorization": "Bearer " + self._token},
            json={"engine_id": self._tts_engine, "message": text,
                  "language": self._tts_language, "cache": False,
                  **({"options": {"voice": self._tts_voice}} if self._tts_voice else {})},
        ) as response:
            if response.status_code != 200:
                raise VoiceMediaError("speech output preparation failed")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > 65_536:
                    raise VoiceMediaError("speech output reference exceeds bound")
        data = json.loads(raw)
        path = data.get("path") if isinstance(data, dict) else None
        if not _valid_speech_path(path):
            raise VoiceMediaError("speech output reference is invalid")
        return path

    async def _prepare_speech(self, socket, text: str) -> tuple[str, str]:
        if (await self._message(socket)).get("type") != "auth_required":
            raise VoiceMediaError("speech provider authentication failed")
        await socket.send(json.dumps({"type": "auth", "access_token": self._token}))
        if (await self._message(socket)).get("type") != "auth_ok":
            raise VoiceMediaError("speech provider authentication failed")
        await socket.send(json.dumps({"id": 1, "type": "assist_pipeline/run",
                                      "pipeline": self._pipeline, "start_stage": "tts",
                                      "end_stage": "tts", "input": {"text": text},
                                      "timeout": self._timeout}))
        run = engine().HaSpeechRun()
        while True:
            audio = run.tts(await self._message(socket))
            if audio is not None:
                return audio


def _valid_speech_path(path: object) -> bool:
    return engine().ha_speech_path(path)
