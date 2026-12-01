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
import json
import struct
import threading
from typing import Any, Protocol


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


async def read_wyoming_event(
    reader: asyncio.StreamReader,
    *,
    max_payload_bytes: int = 4 * 1024 * 1024,
) -> tuple[str, dict[str, Any], bytes] | None:
    """Read one Wyoming protocol event from `reader`, or return `None` on clean EOF."""
    line = await reader.readline()
    if not line:
        return None
    if len(line) > 65_536:
        raise ValueError("wyoming header line exceeds limit")
    header = json.loads(line.decode("utf-8"))
    if not isinstance(header, dict) or not isinstance(header.get("type"), str):
        raise ValueError("invalid wyoming event header")
    ev_type = str(header["type"])
    merged_data: dict[str, Any] = {}
    inline_data = header.get("data")
    if isinstance(inline_data, dict):
        merged_data.update(inline_data)
    data_len = int(header.get("data_length") or 0)
    if data_len < 0 or data_len > 262_144:
        raise ValueError("wyoming data_length out of bounds")
    if data_len > 0:
        raw_extra = await reader.readexactly(data_len)
        extra = json.loads(raw_extra.decode("utf-8"))
        if isinstance(extra, dict):
            merged_data.update(extra)
    payload_len = int(header.get("payload_length") or 0)
    if payload_len < 0 or payload_len > max_payload_bytes:
        raise ValueError("wyoming payload_length out of bounds")
    payload = await reader.readexactly(payload_len) if payload_len > 0 else b""
    return ev_type, merged_data, payload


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

    frame_bytes = max(1, width * max(1, channels))
    usable = len(raw_pcm) - (len(raw_pcm) % frame_bytes)
    if usable <= 0:
        return b""

    mono_samples: list[int] = []
    if width == 2:
        total_shorts = usable // 2
        shorts = struct.unpack(f"<{total_shorts}h", raw_pcm[:usable])
        if channels <= 1:
            mono_samples = list(shorts)
        else:
            for idx in range(0, len(shorts), channels):
                mono_samples.append(int(sum(shorts[idx : idx + channels]) // channels))
    elif width == 1:
        for idx in range(0, usable, max(1, channels)):
            val = (raw_pcm[idx] - 128) * 256
            mono_samples.append(max(-32768, min(32767, val)))
    elif width == 4:
        total_i32 = usable // 4
        ints = struct.unpack(f"<{total_i32}i", raw_pcm[:usable])
        for idx in range(0, len(ints), max(1, channels)):
            mono_samples.append(max(-32768, min(32767, ints[idx] >> 16)))
    else:
        return b""

    if not mono_samples:
        return b""

    if sample_rate != 16000 and sample_rate > 0:
        ratio = sample_rate / 16000.0
        out_len = max(1, int(len(mono_samples) / ratio))
        mono_samples = [
            mono_samples[min(len(mono_samples) - 1, int(i * ratio))]
            for i in range(out_len)
        ]

    return struct.pack(f"<{len(mono_samples)}h", *mono_samples)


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

            buf = bytearray()
            while True:
                while b"\n" not in buf:
                    more = sock.recv(8192)
                    if not more:
                        return None
                    buf.extend(more)
                    if len(buf) > 524_288:
                        return None
                line, rest = bytes(buf).split(b"\n", 1)
                buf = bytearray(rest)
                hdr = json.loads(line.decode("utf-8", errors="replace"))
                if not isinstance(hdr, dict):
                    return None
                d_len = int(hdr.get("data_length") or 0)
                p_len = int(hdr.get("payload_length") or 0)
                need = d_len + p_len
                while len(buf) < need:
                    more = sock.recv(8192)
                    if not more:
                        return None
                    buf.extend(more)
                ev_data: dict[str, Any] = {}
                if isinstance(hdr.get("data"), dict):
                    ev_data.update(hdr["data"])
                if d_len > 0:
                    extra = json.loads(bytes(buf[:d_len]).decode("utf-8", errors="replace"))
                    if isinstance(extra, dict):
                        ev_data.update(extra)
                del buf[:need]
                if hdr.get("type") == "transcript":
                    txt = str(ev_data.get("text") or "").strip()
                    return txt
                if hdr.get("type") == "error":
                    return None
    except Exception:
        return None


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

        language = "nl"
        rate = 16000
        width = 2
        channels = 1
        audio_buf = bytearray()
        max_audio_bytes = 16000 * 2 * 45  # Max 45s per Voice PE utterance

        try:
            while True:
                ev = await asyncio.wait_for(read_wyoming_event(reader), timeout=65.0)
                if ev is None:
                    break
                ev_type, data, payload = ev
                if ev_type == "describe":
                    writer.write(encode_wyoming_event("info", build_wyoming_info_payload()))
                    await writer.drain()
                elif ev_type in {"transcribe", "asr-start"}:
                    if isinstance(data.get("language"), str) and data["language"].strip():
                        language = str(data["language"]).strip()
                    audio_buf.clear()
                elif ev_type == "audio-start":
                    rate = int(data.get("rate") or 16000)
                    width = int(data.get("width") or 2)
                    channels = int(data.get("channels") or 1)
                    audio_buf.clear()
                elif ev_type == "audio-chunk":
                    if data.get("rate"):
                        rate = int(data["rate"])
                    if data.get("width"):
                        width = int(data["width"])
                    if data.get("channels"):
                        channels = int(data["channels"])
                    if payload and len(audio_buf) < max_audio_bytes:
                        take = min(len(payload), max_audio_bytes - len(audio_buf))
                        audio_buf.extend(payload[:take])
                elif ev_type == "audio-stop":
                    pcm_snap = bytes(audio_buf)
                    audio_buf.clear()
                    res = await asyncio.to_thread(
                        self._service.transcribe_voice_pe_pcm16,
                        pcm_snap,
                        sample_rate=rate,
                        width=width,
                        channels=channels,
                        language=language,
                    )
                    transcript = str(res.get("text") or "").strip()
                    writer.write(encode_wyoming_event("transcript", {"text": transcript}))
                    await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
