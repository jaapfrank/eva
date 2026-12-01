"""Fast Postgres-free contract tests for Eva's Wyoming Voice PE STT server (#24)."""

from __future__ import annotations

import asyncio
import struct
from typing import Any

from eva.operations.wyoming_voice_pe import (
    WYOMING_VERSION,
    WyomingVoicePeServer,
    build_wyoming_info_payload,
    encode_wyoming_event,
    normalize_pcm_to_16k_mono_s16le,
    read_wyoming_event,
)


class _StubVoicePeService:
    def __init__(self, *, allow_clients: bool = True, transcript: str = "zet de keukenlamp aan") -> None:
        self.allow_clients = allow_clients
        self.transcript = transcript
        self.calls: list[dict[str, Any]] = []

    def client_permitted(self, host: str | None) -> bool:
        return self.allow_clients and bool(host)

    def transcribe_voice_pe_pcm16(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: int = 16000,
        width: int = 2,
        channels: int = 1,
        language: str = "nl",
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "bytes": len(pcm_bytes),
                "sample_rate": sample_rate,
                "width": width,
                "channels": channels,
                "language": language,
            }
        )
        return {"text": self.transcript, "speaker_match": {"matched": True, "score": 0.95}}


def test_wyoming_info_payload_and_event_codec_roundtrip() -> None:
    info = build_wyoming_info_payload()
    assert info["version"] == WYOMING_VERSION
    assert info["asr"][0]["name"] == "eva_voice_pe_stt"
    assert "nl" in info["asr"][0]["models"][0]["languages"]

    raw = encode_wyoming_event("audio-chunk", {"rate": 16000, "width": 2, "channels": 1}, b"\x01\x02\x03\x04")

    async def _decode() -> tuple[str, dict[str, Any], bytes] | None:
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        return await read_wyoming_event(reader)

    decoded = asyncio.run(_decode())
    assert decoded is not None
    ev_type, data, payload = decoded
    assert ev_type == "audio-chunk"
    assert data == {"rate": 16000, "width": 2, "channels": 1}
    assert payload == b"\x01\x02\x03\x04"


def test_normalize_pcm_handles_16k_passthrough_and_48k_stereo() -> None:
    mono_16k = struct.pack("<4h", 100, -200, 300, -400)
    assert normalize_pcm_to_16k_mono_s16le(mono_16k + b"\xff") == mono_16k

    # 48 kHz stereo (3 frames -> 1 output frame at 16 kHz)
    stereo_48k = struct.pack("<6h", 1000, 1000, 2000, 2000, 3000, 3000)
    out = normalize_pcm_to_16k_mono_s16le(stereo_48k, sample_rate=48000, width=2, channels=2)
    assert len(out) >= 2
    assert len(out) % 2 == 0


def test_wyoming_server_tcp_describe_and_transcribe_roundtrip() -> None:
    svc = _StubVoicePeService(transcript="hoe laat is het")
    server = WyomingVoicePeServer(svc, host="127.0.0.1", port=0)
    bound_port = server.start_background()
    try:
        async def _exchange() -> tuple[tuple[str, dict[str, Any], bytes] | None, tuple[str, dict[str, Any], bytes] | None]:
            reader, writer = await asyncio.open_connection("127.0.0.1", bound_port)
            try:
                # 1. describe -> info
                writer.write(encode_wyoming_event("describe"))
                await writer.drain()
                info_ev = await asyncio.wait_for(read_wyoming_event(reader), timeout=3.0)

                # 2. transcribe + audio-start + audio-chunk + audio-stop -> transcript
                pcm = b"\x00\x00" * 1600
                writer.write(encode_wyoming_event("transcribe", {"language": "nl"}))
                writer.write(encode_wyoming_event("audio-start", {"rate": 16000, "width": 2, "channels": 1}))
                writer.write(encode_wyoming_event("audio-chunk", {"rate": 16000, "width": 2, "channels": 1}, pcm))
                writer.write(encode_wyoming_event("audio-stop"))
                await writer.drain()
                tx_ev = await asyncio.wait_for(read_wyoming_event(reader), timeout=3.0)
                return info_ev, tx_ev
            finally:
                writer.close()
                await writer.wait_closed()

        info_ev, tx_ev = asyncio.run(_exchange())
        assert info_ev is not None and info_ev[0] == "info"
        assert info_ev[1]["asr"][0]["name"] == "eva_voice_pe_stt"
        assert tx_ev is not None and tx_ev[0] == "transcript"
        assert tx_ev[1]["text"] == "hoe laat is het"
        assert len(svc.calls) == 1
        assert svc.calls[0]["language"] == "nl"
    finally:
        server.stop()
