"""One isolated microphone-free renderer. No credentials, persistent state or tool access."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import sys
import unicodedata
import wave
from array import array

from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from av import AudioResampler


def normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).split()).lower().rstrip(".!?…")


async def receive(track, frames, ended):
    resample = AudioResampler(format="s16", layout="mono", rate=24000)
    heard = False
    tail = 0
    while True:
        for chunk in resample.resample(await track.recv()):
            samples = array("h", bytes(chunk.planes[0])[:2 * chunk.samples])
            frames.append(samples)
            if len(frames) > 3250:
                raise ValueError("render limit")
            if max(samples) > 14 or min(samples) < -14:
                heard = True
                tail = 0
            elif heard and ended.is_set():
                # Only samples following verification count. RTP can lag
                # far behind the control event, including at the first word.
                tail += len(samples)
                if tail >= 24000 * 0.32:
                    return


async def verified(channel, messages, text):
    fragments = []
    turn = None
    requested = False
    while True:
        event = json.loads(await messages.get())
        kind = event["type"]
        if kind == "session.started" and not requested:
            requested = True
            for target, words in (("commentary", "Spreek exact uit: " + json.dumps(text)), ("speakable", text)):
                channel.send(json.dumps(dict(type="session.context.append", channel=target,
                                             content=[dict(type="input_text", text=words)])))
        elif kind == "output_transcript.added" and requested:
            fragments.append((event.get("item") or {}).get("text") or event.get("delta") or "")
        elif kind == "turn.created" and requested and not turn and event["turn"]["role"] == "assistant":
            turn = event["turn"]["id"]
        elif kind == "turn.done" and turn and event["turn"]["role"] == "assistant" and event["turn"]["id"] == turn:
            expected = normalized(text)
            if expected and normalized("".join(fragments)) == expected == normalized(event["turn"]["transcript"]):
                return
            raise ValueError("mismatch")
        elif kind not in {"session.usage.updated", "session.context.appended", "turn.delta"}:
            raise ValueError("unexpected event")


async def render(peer):
    messages = asyncio.Queue(maxsize=1024)
    peer.addTrack(AudioStreamTrack())  # generated silence, never a microphone
    channel = peer.createDataChannel("oai-events")
    channel.on("message", messages.put_nowait)
    track = asyncio.get_running_loop().create_future()
    peer.on("track", track.set_result)
    await peer.setLocalDescription(await peer.createOffer())
    print(json.dumps(peer.localDescription.sdp), flush=True)
    job = json.loads(sys.stdin.readline(131072))
    await peer.setRemoteDescription(RTCSessionDescription(sdp=job["sdp"], type="answer"))
    frames, ended = [], asyncio.Event()
    capture = asyncio.create_task(receive(await track, frames, ended))
    try:
        await verified(channel, messages, job["text"])
        ended.set()
        await capture
        while not messages.empty():
            if json.loads(messages.get_nowait())["type"] not in {"session.usage.updated", "session.context.appended"}:
                raise ValueError("extra speech")
    finally:
        capture.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await capture
    sound = [i for i, frame in enumerate(frames) if max(frame) > 14 or min(frame) < -14]
    if not sound:
        raise ValueError("silent")
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", ""))
        for frame in frames[max(0, sound[0]-5):sound[-1]+6]:
            wav.writeframesraw(frame.tobytes())
    return base64.b64encode(out.getvalue()).decode("ascii")


async def main():
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    try:
        print(await asyncio.wait_for(render(peer), 62), flush=True)
    finally:
        await peer.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        sys.exit(1)
