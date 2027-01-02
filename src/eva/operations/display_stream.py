"""Single-use audio on a bounded, microphone-free reader for one display lease."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import queue
import re
import select
import subprocess
import threading
import time
from typing import TYPE_CHECKING

from eva.operations.display_speech import _CAPACITY, _READER, _line
from eva.operations.voice_core_session import InactiveTurn, negotiate_voice
from eva.operations.voice_speaker_routing import require_live_microphone

if TYPE_CHECKING:
    from eva.operations.appliance_realtime_voice import CodexVoiceCall
    from eva.operations.voice_core_session import CoreTurns


_LOCAL_CAPACITY = threading.BoundedSemaphore(1)
_PCM_FRAME_MS = 40
_PCM_BYTES_PER_MS = 48  # 24 kHz mono s16le


def _pcm_bytes(block: str) -> int:
    # Already validated base64. Count the partial onset and tail without
    # copying and decoding the entire clip again.
    return len(block.rstrip("=")) * 3 // 4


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

    def __init__(self, *, local_only=False, capacity=14_400 // _PCM_FRAME_MS + 1):
        self.local_only = local_only
        self.packets = queue.Queue(maxsize=capacity)
        self.connect = threading.Event()
        self.submitted = threading.Event()
        self.stop = threading.Event()
        self.text = ""
        self.key = None
        self.tid = None
        self.claimed = False
        self.reusable = False
        self.identity: tuple[str, ...] | None = None
        self.idle_since: float | None = None
        self.task_until = 0.0
        self.failed = False
        self.phase = "local_offer"
        self.started = time.monotonic()
        self.offer_until = 0.0
        self.bind_until = self.started + 12
        self.parent: tuple[CodexVoiceCall, CoreTurns] | None = None

    def send(self, text):
        self.enqueued = time.monotonic()
        self.idle_since = None
        self.connect.set()
        self.text = text
        self.key = _digest(text)
        self.submitted.set()

    def check(self, service, call, turns=None):
        if self.offer_until and turns is not None:
            with turns.lock:
                if self.offer_expired(time.monotonic()):
                    self.stop.set()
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
                        nonlocal call, turns
                        if self.local_only and proc.poll() is not None:
                            raise EOFError()
                        if call is None:
                            if self.parent is None:
                                if self.stop.is_set() or time.monotonic() >= self.bind_until:
                                    raise InactiveTurn()
                                return
                            call, turns = self.parent
                            self.parent = None
                        self.check(service, call, turns)

                    offer = json.loads(_line(proc, 65536, 5, check))
                    self.phase = "activation"
                    # The local offer alone is harmless. Only an admitted audio
                    # packet or a normal handoff may connect the muted reader.
                    while not self.connect.wait(.2):
                        check()
                        if turns is not None and time.monotonic() - self.started > 12:
                            with turns.lock:
                                if not self.connect.is_set():
                                    self.stop.set()
                                    return
                    check()
                    if call is None:
                        raise InactiveTurn()
                    if self.local_only:
                        if not _CAPACITY.acquire(timeout=.75):
                            raise TimeoutError()
                        self.local_only = False
                        _LOCAL_CAPACITY.release()
                    self.phase = "negotiation"
                    with turns.reader_setup:
                        check()
                        _, reader = negotiate_voice(service, dict(
                            session_id=call.session_id, turn_token=turns.token, offer_sdp=offer,
                            core_voice=1, for_live_call=False, media="render",
                        ))
                    check()
                    if reader.get("media") != "render" or reader.get("protocol") != "codex_v3":
                        raise InactiveTurn()
                    self.phase = "ready"
                    self.reusable = turns.server_pcm and turns.bind_speaker_turn
                    _send(proc.stdin, {"sdp": reader["answer_sdp"], "stream": True,
                                       "pcm": turns.server_pcm, "reuse": self.reusable})
                    if _line(proc, 32, 8, check) != "ready":
                        raise InactiveTurn()
                    while True:
                        self.phase = "submission"
                        while not self.submitted.wait(.2):
                            check()
                            with turns.lock:
                                if not self.submitted.is_set() and not self.claimed and self.expired():
                                    self.stop.set()
                                    return
                        check()
                        self.submitted.clear()
                        self.phase = "playback"
                        _send(proc.stdin, self.text)
                        self.text = ""
                        self._read(proc, check)
                        if not self.reusable:
                            return
                finally:
                    if proc.poll() is None:
                        proc.kill()
        except Exception as exc:
            self.failed = not self.stop.is_set() and not isinstance(exc, InactiveTurn)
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
                # Wake a blocked consumer as soon as the slot is available.
                # A stopped queue is never interpreted as finished playback.
                if self.claimed and self.stop.is_set():
                    try:
                        self.packets.put_nowait(None)
                    except queue.Full:
                        pass

    def offer_expired(self, now):
        return bool(self.offer_until and not self.claimed and now >= self.offer_until)

    def expired(self):
        now = time.monotonic()
        if self.offer_expired(now):
            return True
        if self.idle_since is None:
            return now - self.started > 22
        return now - self.started > 70 or (now - self.idle_since > 18 and now >= self.task_until)

    def _read(self, proc, check):
        # Multiple NDJSON records may arrive in one OS read.
        t0 = time.monotonic()
        data = bytearray()
        first = True
        timing = ""
        done = False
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
                if first and not timing and (times := re.fullmatch(rb"!timing (\d{1,5}) (\d{1,5})", packet)):
                    timing = " audio_ms=%d prefix_ms=%d" % (int(times[1]), int(times[2]))
                    continue
                if packet in (b"!prefix", b"!final"):
                    print("Eva wall transcript rejected reason=" + ("prefix" if packet == b"!prefix" else "final"), flush=True)
                    raise ValueError("reader transcript mismatch")
                if done:
                    if packet != b"ready" or data:
                        raise ValueError("unexpected reader output")
                    self.packets.put(None, timeout=1)
                    return
                if packet == b"done":
                    if first:
                        raise ValueError("silent reader")
                    if self.reusable:
                        done = True
                        continue
                    self.packets.put(None, timeout=1)
                    return
                if not packet or len(packet) > 32768:
                    raise ValueError("invalid packet")
                base64.b64decode(packet, validate=True)
                self.packets.put(packet.decode("ascii"), timeout=1)
                if first:
                    wait = t0 - getattr(self, "enqueued", t0)
                    print("Eva wall first voice packet ms=%d queue_ms=%d%s" %
                          ((time.monotonic()-t0)*1000, wait*1000, timing), flush=True)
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


def _reserve(service, call, turns, *, local_only=False):
    # Caller holds the turns lock. An output never crosses microphones.
    output = turns.reader
    if output and not output.stop.is_set() and not output.claimed and not output.expired():
        if not local_only:
            output.offer_until = 0.0
            output.connect.set()
        return output
    if output:
        output.stop.set()
    return _launch(service, call, turns, local_only=local_only)


def start_local_offer(service):
    """Overlap only the isolated SDP generation with microphone negotiation."""
    return _launch(service, None, None, local_only=True)


def _launch(service, call, turns, *, local_only):
    limit = _LOCAL_CAPACITY if local_only else _CAPACITY
    if not limit.acquire(blocking=False):
        return None
    output = _start_reserved(service, call, turns, local_only=local_only)
    if not output:
        limit.release()
    return output


def _start_reserved(service, call, turns, *, local_only):
    """The reader owns the reserved slot only after a successful start."""
    if turns is None or (turns.server_pcm and not turns.gemini_language):
        output = _Output(local_only=local_only)
    else:
        output = _Output(local_only=local_only, capacity=180)
    if turns is not None:
        turns.reader = output
    if not local_only:
        output.connect.set()
    try:
        threading.Thread(target=output.run, args=(service, call, turns),
                         daemon=True, name="eva-display-render").start()
    except (RuntimeError, OSError):
        output.stop.set()
        return None
    return output


def warm_reader(service, call, turns, tid=None):
    """Prepare a muted local offer, without a transcript or permission to speak."""
    with turns.lock:
        if (tid is not None and tid in turns.seen) or turns.gemini_language or (turns.reader and turns.reader.claimed):
            return
        _reserve(service, call, turns, local_only=True)


def prepare_task_reader(service, call, turns, tid, previous):
    """Connect only the pinned, unpaid reader while the first packet is decoded."""
    with turns.lock:
        now = time.monotonic()
        output = turns.reader
        if (turns.current != previous or tid in turns.seen or not turns.server_audio
                or turns.gemini_language or getattr(turns.reader_voice, "protocol", None) != "codex_v3"
                or (turns.last_clip and turns.last_clip[1] > now)
                or (output and (output.claimed or (output.connect.is_set() and not output.stop.is_set())))):
            return
        if not turns.seen.preview(tid, True, now):
            return
        output = _reserve(service, call, turns, local_only=True)
        if output:
            output.offer_until = now + 6
            output.connect.set()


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
        if words and turns.last_clip and turns.last_clip[1] > time.monotonic():
            from eva.adapters.local_tokenizer import native_text
            if native_text().task_status_request(words):
                # Defer the connection decision until the authorized result is known.
                # A changed text, speaker or lease can never use the old recording.
                return
        # An exact local prediction may skip a connection, never authorize
        # playback. Core still answers and response() rechecks the final text.
        if (scope := _fact_scope(turns)) and _FACTS:
            from eva.operations.public_computation import compute_public
            hint = preview or (compute_public(words, zone=turns.zone) if words else None)
            if hint and _fact_audio(scope, _digest(hint)):
                return
        output = _reserve(service, call, turns)
        if output and preview and len(preview) <= 240 and not output.key and output.idle_since is None:
            output.tid = tid
            output.send(preview)


def response(service, call, turns, tid, text, check, permitted):
    from starlette.responses import StreamingResponse
    from eva.operations.wall_dashboard import wall_guest

    def guest():
        return wall_guest(service, service._load_state())

    def claim(output):
        output.claimed = True
        output.identity = identity
        if not output.key:
            output.send(text)

    audience = guest() if permitted else None
    key = _digest(text)
    pcm_reader = turns.server_pcm and not turns.gemini_language
    with turns.lock:
        if turns.current != tid:
            raise InactiveTurn()
        public = turns.public_fact
        identity = ("public",) if public else turns.reader_identity
        private_task = bool(turns.private_task and turns.server_pcm and identity and identity[0] == "owner")
        if not public and identity and audience:
            if turns.reader:
                turns.reader.stop.set()
            turns.last_clip = None
            raise InactiveTurn()
        scope = _fact_scope(turns) if public else ()
        cached = _fact_audio(scope, key) if scope else ()
        current = turns.reader
        clip, turns.last_clip = turns.last_clip, None
        replay = cached or (clip[2] if clip and clip[0] == key and clip[3] == identity
                            and time.monotonic() < clip[1] else ())
        keep_reader = bool(current and current.idle_since is not None and current.identity == identity
                           and not current.stop.is_set() and not current.expired())
        if current and ((replay and not keep_reader) or (current.key and (current.tid != tid or current.key != key))
                        or (current.idle_since is not None and current.identity != identity)):
            current.stop.set()
        if replay:
            output = _Output(capacity=len(replay) + 1)
            if not keep_reader:
                turns.reader = output
            for block in replay:
                output.packets.put_nowait(block)
            output.packets.put_nowait(None)
            output.key = key
        else:
            output = _reserve(service, call, turns)
        if output:
            claim(output)

    def allowed():
        return permitted() and (public or guest() == audience)

    def wait_for_reader(previous):
        # A retiring reader may still need turns.lock to release its slot.
        # Never block the turn lock or event loop while waiting for it.
        if not _CAPACITY.acquire(timeout=.75):
            return None
        fresh = None
        try:
            if permitted and not allowed():
                return None
            check()
            with turns.lock:
                if turns.current != tid or turns.reader is not previous:
                    return None
                fresh = _start_reserved(service, call, turns, local_only=False)
                if fresh:
                    claim(fresh)
                return fresh
        finally:
            if fresh is None:
                _CAPACITY.release()

    if output is None:
        output = wait_for_reader(current)
        if output is None:
            raise InactiveTurn()

    def retry_reader(previous):
        # The operation is already committed. Only replace a failed renderer
        # on the very same microphone, before any sound left this server.
        with turns.lock:
            if turns.current != tid or turns.reader is not previous or not previous.failed:
                return None
            fresh = _reserve(service, call, turns)
            if fresh:
                claim(fresh)
            return fresh

    async def packets(output: _Output):
        completed = retried = False
        reason = "client"
        field = "pcm24" if turns.server_pcm else "mp3"
        deadline = 0.0
        saved = []
        # Bound both audio duration and the number of blocks. An early
        # partial onset can split one frame into two over the whole clip.
        max_ms = 25_600 if private_task else 9_600
        limit = max_ms // _PCM_FRAME_MS + 1 if pcm_reader else max_ms // 80
        remaining = max_ms * _PCM_BYTES_PER_MS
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
                    print(f"Eva wall retrying silent reader phase={output.phase}", flush=True)
                    output = fresh
                    retried = True
                    deadline = 0.0
                    continue
                try:
                    packet = await asyncio.to_thread(output.packets.get, True, .15)
                except queue.Empty:
                    continue
                if output.stop.is_set():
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
                if not completed and not replay and len(saved) <= limit and remaining >= 0:
                    saved.append(packet)
                    if pcm_reader:
                        remaining -= _pcm_bytes(packet)
                if completed and 0 < len(saved) <= limit and remaining >= 0 and (len(text) <= 240 or private_task):
                    with turns.lock:
                        if turns.current == tid:
                            if scope:
                                _fact_audio(scope, key, tuple(saved))
                            else:
                                turns.last_clip = (key, time.monotonic() + 30, tuple(saved), identity)
                if completed:
                    print(f"Eva wall playback sent format={field}", flush=True)
                body = {"done": True} if completed else {field: packet}
                yield json.dumps({"turn_id": tid, **body}, separators=(",", ":")) + "\n"
                if completed:
                    return
        except RuntimeError:
            reason = "inactive"
        finally:
            with turns.lock:
                # Only a completely delivered local answer may be followed up.
                # A cancelled stream or an intervening turn breaks continuity.
                ref = turns.task_ref
                if ref and ref.source == tid and turns.current == tid:
                    turns.task_ref = ref._replace(delivered=True) if completed and private_task else None
                room = turns.room_ref
                if room and room.source == tid and turns.current == tid:
                    delivered = completed and turns.server_pcm and identity and identity[0] == "owner"
                    turns.room_ref = room._replace(delivered=True) if delivered else None
                # Another authorized question may reuse the fully delivered audio.
                # Never extend its original lifetime on repeated playback.
                if (completed and private_task and replay and clip and turns.current == tid
                        and turns.reader_identity == identity and time.monotonic() < clip[1]):
                    turns.last_clip = clip
                if replay and keep_reader and current and turns.reader is current and turns.current == tid:
                    if completed:
                        # The display queues a replay in one burst. Count idle
                        # time after playout, including any partial packets.
                        size = sum(map(_pcm_bytes, replay)) if turns.server_pcm else 0
                        current.idle_since = time.monotonic() + size / (_PCM_BYTES_PER_MS * 1000)
                    else:
                        current.stop.set()
                if (completed and output.reusable and output.identity is not None
                        and turns.current == tid and turns.reader is output and not output.stop.is_set()):
                    output.key = output.tid = None
                    output.claimed = False
                    output.idle_since = time.monotonic()
                    # A valid task clip suppresses reconnection during recognition.
                    # Keep this reader for a changed result from the same owner.
                    output.task_until = turns.last_clip[1] if private_task and turns.last_clip else 0.0
                else:
                    output.stop.set()
            if not completed:
                print(f"Eva wall playback interrupted reason={reason} packets={len(saved)} retry={int(retried)}", flush=True)

    return StreamingResponse(packets(output), media_type="application/x-ndjson",
                             headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no",
                                      "X-Content-Type-Options": "nosniff",
                                      **({"X-Eva-PCM-Frame-Ms": str(_PCM_FRAME_MS)} if pcm_reader and not replay else {}),
                                      "X-Eva-Buffered-Audio": "1" if replay else "0"})
