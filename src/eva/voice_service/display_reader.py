"""One isolated microphone-free renderer. No credentials, persistent state or tool access."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import re
import sys
import time
import unicodedata
import wave
from collections import deque
from importlib import import_module
from typing import Any

if __package__:
    from eva.voice_service.pcm import _native, plane_s16le
else:
    # Production invokes this file with -I. Load only its adjacent DSP helper
    # without extending sys.path or inheriting the caller's environment.
    from pathlib import Path
    from runpy import run_path
    _pcm = run_path(str(Path(__file__).resolve().with_name("pcm.py")))
    _native, plane_s16le = _pcm["_native"], _pcm["plane_s16le"]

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
    window = _native().DisplaySpeechWindow()
    while True:
        for chunk in resample.resample(await track.recv()):
            samples = plane_s16le(chunk)
            frames.append(samples)
            if len(frames) > 3250:
                raise ValueError("render limit")
            first, last, finished, _ = window.observe(samples, ended.is_set())
            if finished:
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
        self.packets = _native().PcmPacketizer(1920)

    def send(self, frame: Any) -> None:
        if frame is None:
            blocks = self.packets.finish()
        else:
            samples = frame if isinstance(frame, bytes) else plane_s16le(frame)
            blocks = self.packets.push(samples)
        for block in blocks:
            print(base64.b64encode(block).decode("ascii"), flush=True)


class _Signal(asyncio.Event):
    """Keep the first instant only, even when many transcript fragments match."""
    at = 0.0

    def set(self):
        if not self.is_set():
            self.at = time.monotonic()
        super().set()


async def stream_audio(track, submitted, matched, ended, *, pcm=False):
    # Drain RTP during negotiation. Keep a little lead-in for soft consonants.
    codec = PcmPackets() if pcm else Encoder()
    resample = import_module("av").AudioResampler(format="s16p", layout="mono", rate=24000)
    lead = deque(maxlen=5)
    window = _native().DisplaySpeechWindow()
    pending = []
    onset = None
    opening = pcm
    while True:
        for chunk in resample.resample(await track.recv()):
            if not submitted.is_set():
                continue
            chunk.pts = None
            samples = plane_s16le(chunk)
            first, _, finished, nonzero = window.observe(samples, ended.is_set())
            output = samples if pcm else chunk
            if first is None:
                lead.append((output, nonzero))
                continue
            if onset is None:
                onset = time.monotonic()
            if lead:
                # The wall already schedules a jitter buffer. Keep soft onsets
                # and one guard frame, without sending a packet of silence.
                if pcm:
                    while len(lead) > 1 and not lead[0][1]:
                        lead.popleft()
                pending.extend(frame for frame, _ in lead)
                lead.clear()
            pending.append(output)
            if len(pending) > 125:
                raise ValueError("unconfirmed speech")
            if matched.is_set():
                if opening and isinstance(submitted, _Signal) and isinstance(matched, _Signal):
                    audio_ms = int(1000 * (onset - submitted.at))
                    prefix_ms = int(1000 * (matched.at - submitted.at))
                    print(f"!timing {audio_ms} {prefix_ms}", flush=True)
                for frame in pending:
                    codec.send(frame)
                if opening:
                    # Send the verified onset immediately. The wall has 85 ms
                    # of playout lead for the next regular 80 ms block.
                    codec.send(None)
                    opening = False
                pending.clear()
            if finished:
                codec.send(None)
                return


async def stream_script(channel, messages, track, *, pcm=False, reuse=False):
    # A reusable peer belongs to one microphone lease. Never carry the
    # script, codec, timing window or transcript agreement across turns.
    seen = set() if reuse is True and pcm is True else None
    while True:
        submitted, matched, ended = _Signal(), _Signal(), asyncio.Event()
        # Drain RTP while waiting for the next text, including any late tail
        # of the preceding response. Do not feed it into this turn's codec.
        capture = asyncio.create_task(stream_audio(track, submitted, matched, ended, pcm=pcm))
        try:
            if not seen:
                while True:
                    kind = json.loads(await messages.get())["type"]
                    if kind == "session.started":
                        break
                    if kind != "session.usage.updated":
                        raise ValueError("unexpected startup event")
            print("ready", flush=True)
            line = await asyncio.to_thread(sys.stdin.readline, 131072)
            if not line and seen is not None:
                return None
            text = json.loads(line)
            if not normalized(text):
                raise ValueError("invalid input")
            while not messages.empty():
                kind = json.loads(messages.get_nowait())["type"]
                if kind != "session.usage.updated" and not (seen and kind == "session.context.appended"):
                    raise ValueError("unsolicited output")
            submitted.set()
            await verified(channel, messages, text, matched, seen=seen)
            ended.set()
            await capture
            while not messages.empty():
                if json.loads(messages.get_nowait())["type"] not in {"session.usage.updated", "session.context.appended"}:
                    raise ValueError("extra speech")
            if seen is None:
                return "done"
            print("done", flush=True)
            del text, line
        finally:
            capture.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await capture


async def verified(channel, messages, text, matched=None, *, seen=None):
    expected = normalized(text)
    words = "Spreek exact uit: " + json.dumps(text, ensure_ascii=False)
    echoed_instruction = normalized(words)
    fragments = []
    turn = None
    source = None
    requested = False
    while True:
        event: dict[str, Any] = ({"type": "session.started"} if matched is not None and not requested
                 else json.loads(await messages.get()))
        kind = event["type"]
        if kind == "session.started" and not requested:
            requested = True
            # Keep the literal script and its delivery instruction together.
            # Only the script itself may match the provider transcript.
            channel.send(json.dumps(dict(type="session.context.append", channel="speakable",
                                         content=[dict(type="input_text", text=words)]), ensure_ascii=False))
        elif kind == "output_transcript.added" and requested:
            if seen is not None:
                item_id = event.get("turn_id") or (event.get("item") or {}).get("turn_id")
                if item_id:
                    if item_id in seen or (turn and item_id != turn) or (source and item_id != source):
                        raise ValueError("stale transcript")
                    source = item_id
            fragments.append((event.get("item") or {}).get("text") or event.get("delta") or "")
            current = normalized("".join(fragments))
            if matched is not None and current:
                if not expected.startswith(current):
                    raise TranscriptMismatch(partial=True)
                # "Spreek" alone could still be a fragment of the instruction.
                if not echoed_instruction.startswith(current):
                    matched.set()
        elif kind == "turn.created" and requested and not turn and event["turn"]["role"] == "assistant":
            turn = event["turn"]["id"]
            if seen is not None and (not turn or turn in seen or (source and source != turn)):
                raise ValueError("stale turn")
        elif kind == "turn.done" and turn and event["turn"]["role"] == "assistant" and event["turn"]["id"] == turn:
            if expected and normalized("".join(fragments)) == expected == normalized(event["turn"]["transcript"]):
                if seen is not None:
                    seen.add(turn)
                if matched is not None:
                    matched.set()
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
        return await stream_script(
            channel, messages, await track, pcm=job.get("pcm") is True, reuse=job.get("reuse") is True,
        )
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
        result = await asyncio.wait_for(render(peer), 90)
        if result is not None:
            print(result, flush=True)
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
