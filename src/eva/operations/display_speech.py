"""Bounded offload of an authorized display answer. No extra WebRTC peer on Android."""
from __future__ import annotations

import hashlib
import json
import os
import select
import subprocess
import threading
import time
from pathlib import Path

_READER = Path(__file__).resolve().parents[1] / "voice_service" / "display_reader.py"
_CAPACITY = threading.BoundedSemaphore(2)
NOTICE = "Ik miste het einde van je vraag. Wil je die nog eens stellen?"


def configured() -> bool:
    exe = Path(os.environ.get("EVA_DISPLAY_READER_PYTHON", ""))
    return exe.is_absolute() and exe.is_file() and _READER.is_file()


def authorize(turns, tid, text):
    with turns.lock:
        if turns.current == tid and isinstance(text, str) and text.strip():
            turns.expected = (hashlib.sha256(text.encode()).digest(), time.monotonic() + 15)


def speak(service, payload):
    from eva.operations.voice_core_session import InactiveTurn, microphone
    from eva.operations.voice_speaker_routing import require_live_microphone

    call, turns = microphone(service._realtime_hub, payload)
    require_live_microphone(service, call)
    tid, text = payload.get("speech_for"), payload.get("text")
    if not turns.server_audio or not isinstance(tid, str) or not isinstance(text, str) or not text:
        raise InactiveTurn()
    if tid.startswith("notice_") and text == NOTICE and len(tid) <= 64:
        turns.admit(tid)
    else:
        with turns.lock:
            if (not turns.expected or turns.current != tid or time.monotonic() >= turns.expected[1]
                    or hashlib.sha256(text.encode()).digest() != turns.expected[0]):
                raise InactiveTurn()
            turns.expected = None

    def check():
        require_live_microphone(service, call)
        with turns.lock:
            if turns.current != tid:
                raise InactiveTurn()

    audio = ""
    if _CAPACITY.acquire(blocking=False):
        try:
            audio = _render(service, payload, text, check)
        except Exception:
            # The action was already submitted. Never send it again for a failed reading.
            print("Eva display audio unavailable", flush=True)
        finally:
            _CAPACITY.release()
    check()
    return {"turn_id": tid, "wav": audio}


def _line(proc, limit, seconds, check):
    end = time.monotonic() + seconds
    data = bytearray()
    while len(data) < limit and time.monotonic() < end:
        check()
        if not select.select([proc.stdout], [], [], 0.25)[0]:
            continue
        chunk = os.read(proc.stdout.fileno(), min(65536, limit - len(data)))
        if not chunk:
            break
        data.extend(chunk)
        if data.endswith(b"\n"):
            return data.decode("ascii").strip()
    raise TimeoutError("reader")


def _render(service, payload, text, check):
    from eva.operations.voice_core_session import negotiate_voice

    reader = None
    with subprocess.Popen([os.environ["EVA_DISPLAY_READER_PYTHON"], "-I", "-B", str(_READER)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          cwd="/", env={"LANG": "C.UTF-8"}, bufsize=0) as proc:
        try:
            offer = json.loads(_line(proc, 65536, 5, check))
            _, reader = negotiate_voice(service, dict(
                session_id=payload["session_id"], turn_token=payload["turn_token"],
                offer_sdp=offer, core_voice=1, for_live_call=False, media="render",
            ))
            check()
            if reader.get("media") != "render" or reader.get("protocol") != "codex_v3":
                raise ValueError("wrong reader")
            job = (json.dumps({"sdp": reader["answer_sdp"], "text": text}) + "\n").encode()
            if len(job) > 131072 or proc.stdin.write(job) != len(job):
                raise ValueError("reader input")
            proc.stdin.close()
            return _line(proc, 4_300_000, min(55, 10 + len(text)*0.14), check)
        finally:
            if proc.poll() is None:
                proc.kill()
            if reader and reader.get("session_id"):
                service._realtime_hub.stop_session(reader["session_id"])
