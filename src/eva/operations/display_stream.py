"""Short-lived, single-use output on a live display lease. Never handles microphone data."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import queue
import select
import subprocess
import threading
import time

from eva.operations.display_speech import _CAPACITY, _READER, _line
from eva.operations.voice_core_session import InactiveTurn, negotiate_voice
from eva.operations.voice_speaker_routing import require_live_microphone


_LOCAL_CAPACITY = threading.BoundedSemaphore(1)


def _digest(text):
    return hashlib.sha256(text.encode()).digest()


# Service-local, synthetic PCM only. No prompts, private replies or microphone
# samples. Core must independently recompute and authorize the identical fact.
_FACT_LOCK = threading.Lock()
_FACTS: dict[tuple[tuple[str, ...], bytes], tuple[float, tuple[str, ...]]] = {}


def _fact_audio(scope: tuple[str, ...], key: bytes, blocks: tuple[str, ...] = ()) -> tuple[str, ...]:
    with _FACT_LOCK:
        now = time.monotonic()
        for item, (expiry, _) in list(_FACTS.items()):
            if expiry <= now:
                del _FACTS[item]
        if blocks:
            _FACTS[scope, key] = (now + 1800, blocks)
            if len(_FACTS) > 16:
                del _FACTS[next(iter(_FACTS))]
        return _FACTS.get((scope, key), (0, ()))[1]


class _Output:
    """A bounded queue separates the private RTP reader from HTTP backpressure."""

    def __init__(self, *, local_only=False):
        self.local_only = local_only
        self.packets = queue.Queue(maxsize=180)
        self.connect = threading.Event()
        self.submitted = threading.Event()
        self.stop = threading.Event()
        self.text = ""
        self.key = None
        self.tid = None
        self.claimed = False
        self.failed = False
        self.started = time.monotonic()

    def send(self, text):
        self.connect.set()
        self.text = text
        self.key = _digest(text)
        self.submitted.set()

    def check(self, service, call):
        if self.stop.is_set():
            raise InactiveTurn()
        require_live_microphone(service, call)

    def run(self, service, call, turns):
        reader = None
        try:
            if getattr(turns, "gemini_language", None):
                from eva.operations.wall_gemini import render
                asyncio.run(render(service, self, call, turns.gemini_language, turns.gemini_voice))
                return
            with subprocess.Popen(
                [os.environ["EVA_DISPLAY_READER_PYTHON"], "-I", "-B", str(_READER)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd="/", env={"LANG": "C.UTF-8"}, bufsize=0,
            ) as proc:
                try:
                    def check():
                        self.check(service, call)

                    offer = json.loads(_line(proc, 65536, 5, check))
                    # Only the local process and its SDP offer may run ahead of
                    # the handoff. No second provider session for ordinary talk.
                    while not self.connect.wait(.2):
                        check()
                        if time.monotonic() - self.started > 12:
                            with turns.lock:
                                if not self.connect.is_set():
                                    self.stop.set()
                                    return
                    if self.local_only:
                        if not _CAPACITY.acquire(timeout=.75):
                            raise TimeoutError()
                        self.local_only = False
                        _LOCAL_CAPACITY.release()
                    with turns.reader_setup:
                        check()
                        _, reader = negotiate_voice(service, dict(
                            session_id=call.session_id, turn_token=turns.token, offer_sdp=offer,
                            core_voice=1, for_live_call=False, media="render",
                        ))
                    check()
                    if reader.get("media") != "render" or reader.get("protocol") != "codex_v3":
                        raise InactiveTurn()
                    _send(proc.stdin, {"sdp": reader["answer_sdp"], "stream": True, "pcm": turns.server_pcm})
                    if _line(proc, 32, 8, check) != "ready":
                        raise InactiveTurn()
                    while not self.submitted.wait(.2):
                        check()
                        if time.monotonic() - self.started > 22:
                            raise TimeoutError()
                    check()
                    _send(proc.stdin, self.text)
                    self.text = ""
                    self._read(proc, check)
                finally:
                    if proc.poll() is None:
                        proc.kill()
        except Exception as exc:
            self.failed = not isinstance(exc, InactiveTurn)
            self.stop.set()
        finally:
            self.text = ""
            try:
                if reader and reader.get("session_id"):
                    service._realtime_hub.stop_session(reader["session_id"])
            finally:
                if self.local_only:
                    _LOCAL_CAPACITY.release()
                else:
                    _CAPACITY.release()

    def _read(self, proc, check):
        # Multiple NDJSON records may arrive in one OS read.
        t0 = time.monotonic()
        data = bytearray()
        first = True
        while time.monotonic() - t0 < 61:
            check()
            if not select.select([proc.stdout], [], [], .2)[0]:
                continue
            block = os.read(proc.stdout.fileno(), 32768)
            if not block:
                raise EOFError()
            data.extend(block)
            while b"\n" in data:
                packet, _, data = data.partition(b"\n")
                if packet in (b"!prefix", b"!final"):
                    print("Eva wall transcript rejected reason=" + ("prefix" if packet == b"!prefix" else "final"), flush=True)
                    raise ValueError("reader transcript mismatch")
                if packet == b"done":
                    if first:
                        raise ValueError("silent reader")
                    self.packets.put(None, timeout=1)
                    return
                if not packet or len(packet) > 32768:
                    raise ValueError("invalid packet")
                base64.b64decode(packet, validate=True)
                self.packets.put(packet.decode("ascii"), timeout=1)
                if first:
                    print("Eva wall first voice packet ms=%d" % ((time.monotonic()-t0)*1000), flush=True)
                    first = False
            if len(data) > 32768:
                raise ValueError("oversized packet")
        raise TimeoutError()


def _send(pipe, value):
    data = (json.dumps(value, ensure_ascii=False) + "\n").encode()
    if not pipe or len(data) > 131072:
        raise ValueError("invalid reader input")
    while data:
        count = pipe.write(data)
        if not count:
            raise EOFError()
        data = data[count:]


def _reserve(service, call, turns, wait=0.0, *, local_only=False):
    # Caller holds the turns lock. An output never crosses microphones.
    output = turns.reader
    if output and not output.stop.is_set() and not output.claimed and time.monotonic() - output.started < 21:
        if not local_only:
            output.connect.set()
        return output
    if output:
        output.stop.set()
    limit = _LOCAL_CAPACITY if local_only else _CAPACITY
    if not limit.acquire(timeout=wait):
        return None
    output = turns.reader = _Output(local_only=local_only)
    if not local_only:
        output.connect.set()
    try:
        threading.Thread(target=output.run, args=(service, call, turns),
                         daemon=True, name="eva-display-render").start()
    except RuntimeError:
        output.stop.set()
        limit.release()
        return None
    return output


def warm_reader(service, call, turns, tid):
    """Prepare a muted local offer, without a transcript or permission to speak."""
    with turns.lock:
        if tid not in turns.seen and not turns.gemini_language:
            _reserve(service, call, turns, local_only=True)


def _fact_scope(turns) -> tuple[str, ...]:
    return turns.render_scope if turns.server_pcm and not turns.gemini_language else ()


def prepare(service, call, turns, tid, *, speculative=False, preview=None, words: str = ""):
    """Warm the transport. Only the existing public computation may run ahead."""
    with turns.lock:
        if not turns.server_audio:
            return
        if speculative:
            if tid in turns.seen or (turns.reader and turns.reader.claimed and not turns.reader.stop.is_set()):
                return
        elif tid != turns.current:
            return
        # An exact local prediction may skip a connection, never authorize
        # playback. Core still answers and response() rechecks the final text.
        if (scope := _fact_scope(turns)) and _FACTS:
            from eva.operations.public_computation import compute_public
            hint = preview or (compute_public(words, zone=turns.zone) if words else None)
            if hint and _fact_audio(scope, _digest(hint)):
                return
        output = _reserve(service, call, turns)
        if output and preview and len(preview) <= 240 and not output.key:
            output.tid = tid
            output.send(preview)


def response(service, call, turns, tid, text, check, permitted):
    from starlette.responses import StreamingResponse
    from eva.operations.wall_dashboard import wall_guest

    def guest():
        return wall_guest(service, service._load_state())

    audience = guest() if permitted else None
    key = _digest(text)
    with turns.lock:
        if turns.current != tid:
            raise InactiveTurn()
        public = turns.public_fact
        scope = _fact_scope(turns) if public else ()
        cached = _fact_audio(scope, key) if scope else ()
        current = turns.reader
        clip, turns.last_clip = turns.last_clip, None
        replay = cached or (clip[2] if clip and clip[0] == key and time.monotonic() < clip[1] else ())
        if current and (replay or (current.key and (current.tid != tid or current.key != key))):
            current.stop.set()
        if replay:
            output = turns.reader = _Output()
            for block in replay:
                output.packets.put_nowait(block)
            output.packets.put_nowait(None)
            output.key = key
        else:
            output = _reserve(service, call, turns, wait=.75)
        if not output:
            raise InactiveTurn()
        output.claimed = True
        if not output.key:
            output.send(text)

    def allowed():
        return permitted() and (public or guest() == audience)

    def retry_reader(previous):
        # The operation is already committed. Only replace a failed renderer
        # on the very same microphone, before any sound left this server.
        with turns.lock:
            if turns.current != tid or turns.reader is not previous or not previous.failed:
                return None
            fresh = _reserve(service, call, turns)
            if fresh:
                fresh.claimed = True
                fresh.send(text)
            return fresh

    async def packets(output: _Output):
        completed = retried = False
        reason = "client"
        field = "pcm24" if turns.server_pcm else "mp3"
        deadline = 0.0
        saved = []
        try:
            while True:
                check()
                if output.stop.is_set():
                    reason = "reader" if output.failed else "cancelled"
                    if not output.failed or saved or replay or retried:
                        break
                    if permitted and not await asyncio.to_thread(allowed):
                        reason = "audience"
                        break
                    check()
                    fresh = retry_reader(output)
                    if fresh is None:
                        break
                    output = fresh
                    retried = True
                    deadline = 0.0
                    print("Eva wall retrying silent reader", flush=True)
                    continue
                try:
                    packet = await asyncio.to_thread(output.packets.get, True, .15)
                except queue.Empty:
                    continue
                check()
                if permitted and time.monotonic() >= deadline:
                    if not await asyncio.to_thread(allowed):
                        reason = "audience"
                        break
                    deadline = time.monotonic() + .5
                check()
                if output.stop.is_set():
                    continue
                completed = packet is None
                if not completed and not replay and len(saved) < 121:
                    saved.append(packet)
                if completed and 0 < len(saved) <= 120 and len(text) <= 240:
                    with turns.lock:
                        if turns.current == tid:
                            if scope:
                                _fact_audio(scope, key, tuple(saved))
                            else:
                                turns.last_clip = (key, time.monotonic() + 30, tuple(saved))
                if completed:
                    print(f"Eva wall playback sent format={field}", flush=True)
                body = {"done": True} if completed else {field: packet}
                yield json.dumps({"turn_id": tid, **body}, separators=(",", ":")) + "\n"
                if completed:
                    return
        except RuntimeError:
            reason = "inactive"
        finally:
            output.stop.set()
            if not completed:
                print(f"Eva wall playback interrupted reason={reason} packets={len(saved)} retry={int(retried)}", flush=True)

    return StreamingResponse(packets(output), media_type="application/x-ndjson",
                             headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no",
                                      "X-Content-Type-Options": "nosniff"})
