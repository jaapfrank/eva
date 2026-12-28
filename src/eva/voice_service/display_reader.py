"""One isolated microphone-free renderer. No credentials, persistent state or tool access."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import re
import sys
import unicodedata
import wave
from collections import deque
from importlib import import_module
from typing import Any

if __package__:
    from eva.voice_service.pcm import peak_s16le
else:
    # Production invokes this file with -I. Load only its adjacent DSP helper
    # without extending sys.path or inheriting the caller's environment.
    from pathlib import Path
    from runpy import run_path
    peak_s16le = run_path(str(Path(__file__).resolve().with_name("pcm.py")))["peak_s16le"]

# Quotation typography can differ between the submitted text and its echo.
# Keep word boundaries, apostrophes, numbers and all other punctuation intact.
_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})


def normalized(text):
    value = " ".join(unicodedata.normalize("NFC", text).translate(_QUOTES).split()).lower().rstrip(".!?…")

    # An echo can space the percent sign independently of the digits.
    return re.sub(r"(?<=[0-9]) %(?=$|[ .,!?;:])", "%", value)


class TranscriptMismatch(ValueError):
    def __init__(self, *, partial: bool):
        super().__init__("mismatch")
        self.partial = partial


async def receive(track, frames, ended):
    resample = import_module("av").AudioResampler(format="s16", layout="mono", rate=24000)
    first = last = None
    tail = 0
    while True:
        for chunk in resample.resample(await track.recv()):
            samples = bytes(chunk.planes[0])[:2 * chunk.samples]
            frames.append(samples)
            if len(frames) > 3250:
                raise ValueError("render limit")
            if peak_s16le(samples) > 14:
                last = len(frames) - 1
                if first is None:
                    first = last
                tail = 0
            elif first is not None and last is not None and ended.is_set():
                # Only samples following verification count. RTP can lag
                # far behind the control event, including at the first word.
                tail += chunk.samples
                if tail >= 24000 * 0.32:
                    return first, last


class Encoder:
    """Emit complete MPEG frames. One codec instance retains timing and priming."""

    def __init__(self):
        self.codec = import_module("av").CodecContext.create("libmp3lame", "w")
        self.codec.sample_rate = 24000
        self.codec.layout = "mono"
        self.codec.format = "s16p"
        self.codec.bit_rate = 96000
        self.packets = []
        self.started = False

    def send(self, frame):
        for packet in self.codec.encode(frame):
            self.packets.append(bytes(packet))
        if self.packets and (frame is None or len(self.packets) >= (4 if self.started else 6)):
            print(base64.b64encode(b"".join(self.packets)).decode("ascii"), flush=True)
            self.started = True
            self.packets.clear()


class PcmPackets:
    """80 ms of 24 kHz mono s16le per line. Keep the final partial packet."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def send(self, frame: Any) -> None:
        if frame is not None:
            self.buffer.extend(bytes(frame.planes[0])[:2 * frame.samples])
        while self.buffer and (frame is None or len(self.buffer) >= 3840):
            print(base64.b64encode(self.buffer[:3840]).decode("ascii"), flush=True)
            del self.buffer[:3840]


async def stream_audio(track, submitted, matched, ended, *, pcm=False):
    # Drain RTP during negotiation. Keep a little lead-in for soft consonants.
    codec = PcmPackets() if pcm else Encoder()
    resample = import_module("av").AudioResampler(format="s16p", layout="mono", rate=24000)
    lead = deque(maxlen=5)
    heard = False
    tail = 0
    pending = []
    while True:
        for chunk in resample.resample(await track.recv()):
            if not submitted.is_set():
                continue
            samples = bytes(chunk.planes[0])[:2 * chunk.samples]
            chunk.pts = None
            if peak_s16le(samples) > 14:
                heard = True
                tail = 0
            elif not heard:
                lead.append(chunk)
                continue
            elif ended.is_set():
                tail += chunk.samples
            if lead:
                # The wall already schedules a jitter buffer. Keep soft onsets
                # and one guard frame, without sending a packet of silence.
                if pcm:
                    while len(lead) > 1 and not any(bytes(lead[0].planes[0])[:2 * lead[0].samples]):
                        lead.popleft()
                pending.extend(lead)
                lead.clear()
            pending.append(chunk)
            if len(pending) > 125:
                raise ValueError("unconfirmed speech")
            if matched.is_set():
                for frame in pending:
                    codec.send(frame)
                pending.clear()
            if tail >= 7680:
                codec.send(None)
                return


async def stream_script(channel, messages, track, *, pcm=False):
    submitted, matched, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    capture = asyncio.create_task(stream_audio(track, submitted, matched, ended, pcm=pcm))
    try:
        while True:
            kind = json.loads(await messages.get())["type"]
            if kind == "session.started":
                break
            if kind != "session.usage.updated":
                raise ValueError("unexpected startup event")
        print("ready", flush=True)
        text = json.loads(await asyncio.to_thread(sys.stdin.readline, 131072))
        if not normalized(text):
            raise ValueError("invalid input")
        while not messages.empty():
            if json.loads(messages.get_nowait())["type"] != "session.usage.updated":
                raise ValueError("unsolicited output")
        submitted.set()
        await verified(channel, messages, text, matched)
        ended.set()
        await capture
        while not messages.empty():
            if json.loads(messages.get_nowait())["type"] not in {"session.usage.updated", "session.context.appended"}:
                raise ValueError("extra speech")
        return "done"
    finally:
        capture.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await capture


async def verified(channel, messages, text, matched=None):
    fragments = []
    turn = None
    requested = False
    while True:
        event: dict[str, Any] = ({"type": "session.started"} if matched is not None and not requested
                 else json.loads(await messages.get()))
        kind = event["type"]
        if kind == "session.started" and not requested:
            requested = True
            for target, words in (("commentary", "Spreek exact uit: " + json.dumps(text)), ("speakable", text)):
                channel.send(json.dumps(dict(type="session.context.append", channel=target,
                                             content=[dict(type="input_text", text=words)])))
        elif kind == "output_transcript.added" and requested:
            fragments.append((event.get("item") or {}).get("text") or event.get("delta") or "")
            current = normalized("".join(fragments))
            if matched is not None and current:
                if not normalized(text).startswith(current):
                    raise TranscriptMismatch(partial=True)
                matched.set()
        elif kind == "turn.created" and requested and not turn and event["turn"]["role"] == "assistant":
            turn = event["turn"]["id"]
        elif kind == "turn.done" and turn and event["turn"]["role"] == "assistant" and event["turn"]["id"] == turn:
            expected = normalized(text)
            if expected and normalized("".join(fragments)) == expected == normalized(event["turn"]["transcript"]):
                return
            raise TranscriptMismatch(partial=False)
        elif kind not in {"session.usage.updated", "session.context.appended", "turn.delta"}:
            raise ValueError("unexpected event")


async def render(peer):
    rtc = import_module("aiortc")
    messages = asyncio.Queue(maxsize=1024)
    peer.addTrack(rtc.AudioStreamTrack())  # generated silence, never a microphone
    channel = peer.createDataChannel("oai-events")
    channel.on("message", messages.put_nowait)
    track = asyncio.get_running_loop().create_future()
    peer.on("track", track.set_result)
    await peer.setLocalDescription(await peer.createOffer())
    print(json.dumps(peer.localDescription.sdp), flush=True)
    job = json.loads(sys.stdin.readline(131072))
    await peer.setRemoteDescription(rtc.RTCSessionDescription(sdp=job["sdp"], type="answer"))
    if job.get("stream") is True:
        return await stream_script(channel, messages, await track, pcm=job.get("pcm") is True)
    frames, ended = [], asyncio.Event()
    capture = asyncio.create_task(receive(await track, frames, ended))
    try:
        await verified(channel, messages, job["text"])
        ended.set()
        first, last = await capture
        while not messages.empty():
            if json.loads(messages.get_nowait())["type"] not in {"session.usage.updated", "session.context.appended"}:
                raise ValueError("extra speech")
    finally:
        capture.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await capture
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", ""))
        for frame in frames[max(0, first-5):last+6]:
            wav.writeframesraw(frame)
    return base64.b64encode(out.getvalue()).decode("ascii")


async def main():
    rtc = import_module("aiortc")
    peer = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
    try:
        print(await asyncio.wait_for(render(peer), 90), flush=True)
    except TranscriptMismatch as error:
        print("!prefix" if error.partial else "!final", flush=True)
        raise
    finally:
        await peer.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        sys.exit(1)
