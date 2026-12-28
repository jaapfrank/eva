"""Wyoming TCP Speech-to-Text + Biometric Speaker Recognition server for Home Assistant Voice PE.

Allows stock ESPHome Home Assistant Voice PE satellites (`Hey Eva`) to keep 100% original firmware
(hardware wake-word, echo cancellation, LED ring, mute switch) while streaming their raw 16 kHz PCM
utterances through Home Assistant Assist to Eva. Eva simultaneously:
1. Extracts the 64-D biometric voiceprint (`check_living_voice`) to identify Jaap / Lola / unknown guest;
2. Transcribes the Dutch speech (OpenAI `gpt-4o-mini-transcribe` -> upstream LAN Whisper `:10300` -> local Vosk NL);
3. Binds `(transcript, timestamp, speaker_match)` with a short TTL so the immediately following
   `eva2_voice` `/internal/v1/ha-voice/turns` request receives verified speaker identity!
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import struct
import threading
from typing import Any, Protocol
import unicodedata

from eva.operations.native_rust_bridge import NativeWyoming, open_native_wyoming


WYOMING_VERSION = "1.5.4"
DEFAULT_WYOMING_STT_PORT = 10310


class VoicePeServicePort(Protocol):
    def client_permitted(self, host: str | None) -> bool: ...
    def transcribe_voice_pe_pcm16(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: int = 16000,
        width: int = 2,
        channels: int = 1,
        language: str = "nl",
    ) -> dict[str, Any]: ...


def build_wyoming_info_payload() -> dict[str, Any]:
    """Return official `rhasspy/wyoming` `info` capability payload for Home Assistant discovery."""
    return {
        "version": WYOMING_VERSION,
        "asr": [
            {
                "name": "eva_voice_pe_stt",
                "description": "Eva Spraak & Gezins-Stemherkenning (Voice PE)",
                "attribution": {
                    "name": "Eva Thuisserver",
                    "url": "https://github.com/jaapfrank/eva",
                },
                "installed": True,
                "version": "2.0.0",
                "models": [
                    {
                        "name": "eva-nl-biometric",
                        "description": "Nederlandse Spraakherkenning + 64-D Stemherkenning",
                        "attribution": {
                            "name": "Eva Thuisserver",
                            "url": "https://github.com/jaapfrank/eva",
                        },
                        "installed": True,
                        "version": "2.0.0",
                        "languages": ["nl", "nl-NL", "nl-BE", "en"],
                    }
                ],
            }
        ],
        "tts": [],
        "handle": [],
        "intent": [],
        "wake": [],
        "mic": [],
        "snd": [],
    }


def encode_wyoming_event(
    event_type: str,
    data: dict[str, Any] | None = None,
    payload: bytes = b"",
) -> bytes:
    """Serialize one Wyoming protocol event (`header_line + data_bytes + payload_bytes`)."""
    data_bytes = (
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if data
        else b""
    )
    header: dict[str, Any] = {
        "type": event_type,
        "version": WYOMING_VERSION,
    }
    if data_bytes:
        header["data_length"] = len(data_bytes)
    if payload:
        header["payload_length"] = len(payload)
    header_line = (json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    return header_line + data_bytes + payload


_MAX_HEADER = 65_536
_MAX_DATA = 262_144
_MAX_PAYLOAD = 4 * 1024 * 1024
_DEFAULT_FORMAT = (16000, 2, 1)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate Wyoming field")
    return obj


def _header(line: bytes, max_payload: int) -> tuple[str, dict[str, Any], int, int]:
    if len(line) > _MAX_HEADER or not line.endswith(b"\n"):
        raise ValueError("invalid Wyoming header length")
    header = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object)
    kind = header.get("type") if isinstance(header, dict) else None
    if (not isinstance(kind, str) or not kind.strip() or len(kind.encode()) > 128
            or any(unicodedata.category(c) == "Cc" for c in kind)):
        raise ValueError("invalid Wyoming event header")
    data = header.get("data")
    d_len = header.get("data_length", 0)
    p_len = header.get("payload_length", 0)
    if type(d_len) is not int or not 0 <= d_len <= _MAX_DATA:
        raise ValueError("Wyoming data_length out of bounds")
    if type(p_len) is not int or not 0 <= p_len <= min(max_payload, _MAX_PAYLOAD):
        raise ValueError("Wyoming payload_length out of bounds")
    if data is not None and not isinstance(data, dict):
        raise ValueError("invalid Wyoming inline data")
    return kind, data or {}, d_len, p_len


def _merge(data: dict[str, Any], raw: bytes) -> None:
    extra = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(extra, dict):
        raise ValueError("invalid Wyoming data")
    data.update(extra)


async def read_wyoming_event(
    reader: asyncio.StreamReader,
    *,
    max_payload_bytes: int = _MAX_PAYLOAD,
) -> tuple[str, dict[str, Any], bytes] | None:
    """Read one bounded frame, or return None on clean EOF."""
    line = await reader.readline()
    if not line:
        return None
    kind, data, d_len, p_len = _header(line, max_payload_bytes)
    if d_len:
        _merge(data, await reader.readexactly(d_len))
    return kind, data, await reader.readexactly(p_len) if p_len else b""


def _audio_format(rate: int, width: int, channels: int) -> tuple[int, int, int]:
    if (type(rate) is not int or not 8000 <= rate <= 192000 or type(width) is not int
            or width not in (1, 2, 4) or type(channels) is not int or not 1 <= channels <= 8):
        raise ValueError("unsupported Wyoming audio format")
    return rate, width, channels


class _PcmTurn:
    """Fallback for older libraries. Carry only the incomplete frame across packets."""

    def __init__(self) -> None:
        self.format = _DEFAULT_FORMAT
        self.received = 0
        self.tail = b""
        self.pcm = bytearray()

    def append(self, data: dict[str, Any], payload: bytes) -> None:
        rate, width, channels = self.format
        fmt = _audio_format(data.get("rate", rate), data.get("width", width), data.get("channels", channels))
        if self.received and fmt != self.format:
            raise ValueError("audio format changed within a Wyoming turn")
        self.format = fmt
        rate, width, channels = fmt
        step = channels * width
        start = self.received // step
        self.received += len(payload)
        if self.received > 45 * rate * step:
            raise ValueError("Wyoming turn exceeds 45 seconds")
        if fmt == _DEFAULT_FORMAT:
            self.pcm.extend(payload)
            return
        frames = self.tail + payload
        end = self.received // step
        self.tail = frames[(end - start) * step:]
        ratio = rate / 16000.0
        shorts = struct.Struct(f"<{channels}h")
        while (index := int((len(self.pcm) // 2) * ratio)) < end:
            offset = (index - start) * step
            if width == 2:
                val = sum(shorts.unpack_from(frames, offset)) // channels
            elif width == 1:
                val = (frames[offset] - 128) * 256
            else:
                val = struct.unpack_from("<h", frames, offset + 2)[0]
            self.pcm.extend(struct.pack("<h", val))

    def finish(self) -> bytes:
        rate, width, channels = self.format
        frames = self.received // (width * channels)
        samples = max(1, int(frames / (rate / 16000.0))) if frames else 0
        return bytes(memoryview(self.pcm)[:2 * samples])


def normalize_pcm_to_16k_mono_s16le(
    raw_pcm: bytes,
    *,
    sample_rate: int = 16000,
    width: int = 2,
    channels: int = 1,
) -> bytes:
    """Convert incoming PCM audio (e.g. 16k/48k, mono/stereo, 16-bit) to 16 kHz mono s16le."""
    if not raw_pcm:
        return b""
    _audio_format(sample_rate, width, channels)
    if len(raw_pcm) > 45 * sample_rate * channels * width:
        raise ValueError("Wyoming turn exceeds 45 seconds")
    if sample_rate == 16000 and width == 2 and channels == 1:
        return raw_pcm[: len(raw_pcm) - (len(raw_pcm) % 2)]

    try:
        from eva.operations.native_rust_bridge import native_pcm_normalize_16k_mono

        fast_pcm = native_pcm_normalize_16k_mono(
            raw_pcm,
            sample_rate=sample_rate,
            width=width,
            channels=channels,
        )
        if fast_pcm is not None:
            return fast_pcm
    except Exception:
        pass

    turn = _PcmTurn()
    turn.append({"rate": sample_rate, "width": width, "channels": channels}, raw_pcm)
    return turn.finish()


def query_upstream_wyoming_asr(
    host: str,
    port: int,
    pcm16_16k_mono: bytes,
    *,
    language: str = "nl",
    timeout_s: float = 6.0,
) -> str | None:
    """Forward 16 kHz mono PCM to an upstream Wyoming Whisper server (e.g. HA OS `:10300`) if reachable."""
    import socket

    if not pcm16_16k_mono:
        return None
    try:
        with socket.create_connection((host, port), timeout=1.2) as sock:
            sock.settimeout(timeout_s)
            sock.sendall(encode_wyoming_event("transcribe", {"language": language or "nl"}))
            sock.sendall(
                encode_wyoming_event(
                    "audio-start",
                    {"rate": 16000, "width": 2, "channels": 1},
                )
            )
            chunk_sz = 16_000  # 0.5s chunks
            for offset in range(0, len(pcm16_16k_mono), chunk_sz):
                piece = pcm16_16k_mono[offset : offset + chunk_sz]
                sock.sendall(
                    encode_wyoming_event(
                        "audio-chunk",
                        {"rate": 16000, "width": 2, "channels": 1},
                        payload=piece,
                    )
                )
            sock.sendall(encode_wyoming_event("audio-stop"))

            with sock.makefile("rb") as stream:
                budget = _MAX_PAYLOAD
                for _ in range(256):
                    line = stream.readline(_MAX_HEADER + 1)
                    if not line:
                        return None
                    kind, data, d_len, p_len = _header(line, _MAX_PAYLOAD)
                    budget -= len(line) + d_len + p_len
                    if budget < 0:
                        return None
                    if d_len:
                        raw = stream.read(d_len)
                        if len(raw) != d_len:
                            return None
                        _merge(data, raw)
                    if p_len and len(stream.read(p_len)) != p_len:
                        return None
                    if kind == "transcript":
                        text = data.get("text")
                        return text.strip() if isinstance(text, str) else None
                    if kind == "error":
                        return None
            return None
    except (OSError, ValueError, RecursionError):
        return None


async def _reference_requests(reader: asyncio.StreamReader) -> AsyncIterator[tuple[bytes, str] | None]:
    turn = _PcmTurn()
    language = "nl"
    while (event := await asyncio.wait_for(read_wyoming_event(reader), timeout=65.0)) is not None:
        kind, data, payload = event
        if payload and kind in ("describe", "transcribe", "asr-start", "audio-start", "audio-stop"):
            raise ValueError("unexpected Wyoming payload")
        if kind == "describe":
            yield None
        elif kind in ("transcribe", "asr-start"):
            code = data.get("language")
            if code is None:
                code = ""
            if (not isinstance(code, str) or len(code.encode()) > 64
                    or any(unicodedata.category(c) == "Cc" for c in code)):
                raise ValueError("invalid Wyoming language")
            language = code.strip() or "nl"
            turn = _PcmTurn()
        elif kind == "audio-start":
            turn = _PcmTurn()
            turn.append(data, b"")
        elif kind == "audio-chunk":
            turn.append(data, payload)
        elif kind == "audio-stop":
            request = turn.finish(), language
            turn, language = _PcmTurn(), "nl"
            yield request
            del request


async def _native_requests(
    reader: asyncio.StreamReader, decoder: NativeWyoming,
) -> AsyncIterator[tuple[bytes, str] | None]:
    # Preserve the event deadline even if a partial header arrives byte by byte.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 65.0
    while True:
        async with asyncio.timeout_at(deadline):
            packet = await reader.read(65_536)
        if not packet:
            return
        while packet:
            used, action, pcm, language = decoder.feed(packet)
            packet = packet[used:]
            if action == 1:
                yield None
            elif action == 2:
                yield pcm, language
                del pcm
            if action:
                deadline = loop.time() + 65.0


class WyomingVoicePeServer:
    """Background asyncio TCP server implementing Wyoming ASR + Biometric Speaker ID."""

    def __init__(
        self,
        service: VoicePeServicePort,
        *,
        host: str = "0.0.0.0",
        port: int = DEFAULT_WYOMING_STT_PORT,
    ) -> None:
        self._service = service
        self._host = host
        self._requested_port = port
        self.bound_port: int = port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start_background(self) -> int:
        """Start the TCP listener in a daemon thread and return the bound port."""
        if self._thread is not None and self._thread.is_alive():
            return self.bound_port

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                srv = loop.run_until_complete(
                    asyncio.start_server(
                        self._handle_client,
                        host=self._host,
                        port=self._requested_port,
                    )
                )
                self._server = srv
                if srv.sockets:
                    self.bound_port = int(srv.sockets[0].getsockname()[1])
                self._ready.set()
                loop.run_forever()
            except Exception:
                self._ready.set()
            finally:
                try:
                    if self._server is not None:
                        self._server.close()
                        loop.run_until_complete(self._server.wait_closed())
                except Exception:
                    pass
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()

        self._thread = threading.Thread(target=_runner, name="eva-wyoming-voice-pe", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=4.0)
        return self.bound_port

    def stop(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if isinstance(peer, tuple) and peer else None
        if not self._service.client_permitted(peer_ip):
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        decoder = None
        try:
            decoder = open_native_wyoming()
            requests = _native_requests(reader, decoder) if decoder is not None else _reference_requests(reader)
            async for request in requests:
                if request is None:
                    writer.write(encode_wyoming_event("info", build_wyoming_info_payload()))
                else:
                    pcm, language = request
                    transcript = ""
                    if pcm:
                        res = await asyncio.to_thread(
                            self._service.transcribe_voice_pe_pcm16,
                            pcm, sample_rate=16000, width=2, channels=1, language=language,
                        )
                        transcript = str(res.get("text") or "").strip()
                    del pcm, request
                    writer.write(encode_wyoming_event("transcript", {"text": transcript}))
                await writer.drain()
        except Exception:
            # Close this connection on invalid input or a provider failure.
            # Provider errors may contain private transcripts or credentials.
            pass
        finally:
            if decoder is not None:
                decoder.close()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
