"""One foreground Core admission per completed microphone turn. No provider authority."""

from __future__ import annotations

from concurrent.futures import Future
import hashlib
import http.client
import json
import re
import secrets
import threading
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from eva.adapters.local_tokenizer import native_text
from eva.operations.spoken_fact_request import FactRequest, wall_followup


def live_choice(state: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve the same persisted model and voice for every live microphone."""
    from eva.application.task_runtime import engine
    from eva.operations.appliance_realtime_voice import VALID_REALTIME_MODELS

    config = state.get("realtime_voice")
    return engine().live_voice_choice(dict(config) if isinstance(config, Mapping) else {}, VALID_REALTIME_MODELS)


def direct_openai_key(value: str | None) -> str:
    """Resolve the actual transport, including the local fallback marker."""
    key = (value or "").strip()
    return "" if key == "eva-local-keyless-endpoint" else key


def prepare_standby(service) -> dict[str, bool]:
    """Prepare a local process, without opening WebRTC or sending any audio."""
    lease = service.runtime_root / "model-lease" / "auth.json"
    if not service.dry_run_apply and (lease.is_file() or service.codex_auth_file.is_file()):
        state = service._load_state()
        config = state.get("realtime_voice")
        paid = isinstance(config, Mapping) and config.get("allow_paid_audio_api") is True
        # Opt-in alone does not mean that the dial has a usable direct key.
        if (not live_choice(state)["model"].startswith("gemini")
                and not (paid and direct_openai_key(service._find_realtime_api_key("openai")))):
            from eva.operations.display_speech import configured
            if configured():
                # Load the installed recognizer asynchronously. No capture, audio
                # or per-turn state until an admitted microphone actually connects.
                from eva.operations.wall_task_audio import warm
                warm(service)
            service._realtime_hub.warm_standby_async(lease, service.codex_auth_file, target_count=1)
    return {"ok": True}


def audio_key(service, kind: str) -> str | None:
    """Only explicit audio opt-in can release a configured provider key."""
    raw_rt = service._load_state().get("realtime_voice")
    if not isinstance(raw_rt, Mapping) or raw_rt.get("allow_paid_audio_api") is not True:
        return None
    if kind not in {"openai", "gemini"}:
        return None
    slot = "openai_realtime" if kind == "openai" else "gemini_live"
    hub = service._integration_hub()
    if slot in hub.vault.list_metadata():
        try:
            _, secret = hub.vault.use_secret_for_approved_device(
                device_id=slot, is_device_approved=True, callback=lambda u, s: (u, s),
            )
            if secret.strip():
                return secret.strip()
        except Exception:
            pass
    return None


_PaidRender = Future[tuple[bytes, str] | None]


class _SpeechGroup:
    """One utterance in progress. Only overlapping callers can share a paid result."""

    def __init__(self) -> None:
        self.active: dict[bytes, _PaidRender] = {}
        self.waiters: dict[object, dict[bytes, _PaidRender]] = {}


class SpeechFallback:
    """Share only a currently overlapping paid attempt on this appliance."""

    def __init__(self) -> None:
        self._speech_lock = threading.Lock()
        self._speech_groups: dict[tuple[str, bytes], _SpeechGroup] = {}

    def synthesize(self, clean_text: str, lang_profile, primary, credential) -> tuple[bytes, str] | None:
        from eva.operations.appliance_realtime_voice import SpeechSynthesisBusy

        # Join before the local retry. It may outlast another screen's entire
        # paid request. Never retain a completed result for a later arrival.
        scope = (lang_profile.code, hashlib.sha256(clean_text.encode()).digest())
        ticket = object()
        with self._speech_lock:
            group = self._speech_groups.setdefault(scope, _SpeechGroup())
            attempts = group.waiters[ticket] = group.active.copy()
        try:
            try:
                neural = primary(clean_text, language=lang_profile.code)
            except SpeechSynthesisBusy:
                return None
            if neural is not None:
                return neural

            return self._share_paid_speech(
                group, attempts, clean_text, lang_profile.openai_tts_instruction, credential,
            )
        finally:
            with self._speech_lock:
                del group.waiters[ticket]
                if not group.waiters:
                    del self._speech_groups[scope]

    def _share_paid_speech(
        self, group: _SpeechGroup, attempts: dict[bytes, _PaidRender], text: str, instruction: str, credential,
    ) -> tuple[bytes, str] | None:
        try:
            # Each screen must still have its own current opt-in and credential.
            api_key = credential("openai")
            if not api_key:
                return None
            body = json.dumps({
                "model": "gpt-4o-mini-tts", "voice": "marin",
                "instructions": instruction,
                "input": text, "response_format": "mp3",
            }).encode("utf-8")
            key = hashlib.sha256(api_key.encode()).digest() + hashlib.sha256(body).digest()
            with self._speech_lock:
                pending = attempts.get(key)
                if pending is None:
                    pending = group.active[key] = _PaidRender()
                    for waiter in group.waiters.values():
                        waiter.setdefault(key, pending)
                    leader = True
                else:
                    leader = False
            if not leader:
                return pending.result(timeout=10.0)
            result = None
            try:
                result = self._paid_speech(api_key, body)
                return result
            finally:
                with self._speech_lock:
                    del group.active[key]
                    pending.set_result(result)
        except Exception:
            return None

    @staticmethod
    def _paid_speech(api_key: str, body: bytes) -> tuple[bytes, str] | None:
        conn = http.client.HTTPSConnection("api.openai.com", timeout=10.0)
        try:
            conn.request(
                "POST", "/v1/audio/speech", body=body,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            audio = resp.read(4_194_304)
            return (audio, "audio/mpeg") if resp.status == 200 and len(audio) > 256 else None
        finally:
            conn.close()

class InactiveTurn(RuntimeError):
    status_code = 409

    def __init__(self) -> None:
        super().__init__("Deze spreekbeurt is niet meer actief.")


class _ReaderVoice(NamedTuple):
    """Public transport settings pinned to one validated microphone lease."""

    protocol: str
    requested_model: str
    resolved_model: str
    voice: str
    language: str


class _TaskReference(NamedTuple):
    token: str | None  # Only a local lookup carries a token. Core owns its own history.
    speaker: str
    source: str
    until: float
    delivered: bool = False


class _RoomReference(NamedTuple):
    subject: tuple[str, bool]
    speaker: str
    source: str
    until: float
    depth: int = 1
    delivered: bool = False


class CoreTurns:
    """Transport bookkeeping lives only on the lease. Never keep a second transcript."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.seen = native_text().VoiceInputs()
        self.token = secrets.token_urlsafe(32)
        self.zone: str | None = None
        self.local = False
        self.bind_speaker_turn = False
        self.server_audio = False
        self.server_pcm = False
        self.gemini_language: str | None = None
        self.gemini_voice: str | None = None
        self.surface = ""
        self.last_clip: tuple[bytes, float, tuple[str, ...], tuple[str, ...] | None] | None = None
        self.last_public: tuple[FactRequest, float] | None = None
        self.task_enabled = False
        self.task_playback_proof = False
        self.private_task = False
        self.task_match: tuple[str, str, float, str] | None = None
        self.task_ref: _TaskReference | None = None
        self.room_ref: _RoomReference | None = None
        self.public_fact = False
        self.render_scope: tuple[str, ...] = ()
        self.reader_voice: _ReaderVoice | None = None
        self.reader_identity: tuple[str, ...] | None = None
        self.reader: Any = None
        self.opening: tuple[str, Any] | None = None
        self.reader_setup = threading.Lock()
        self.current: str | None = None
        self.expected: tuple[bytes, float] | None = None

    def preview(self, turn_id: str) -> None:
        with self.lock:
            if not self.seen.preview(turn_id, self.server_audio, time.monotonic()):
                raise InactiveTurn()

    def admit(self, turn_id: str, *, words: str = "", played_turn_id: object = None) -> None:
        with self.lock:
            previous = self.task_ref
            room = self.room_ref
            self._admit_locked(turn_id)
            # The browser can confirm only the last drained PCM turn. It
            # never supplies the subject, value, identity or source authority.
            if (room and room.delivered and room.depth <= 6 and room.source == played_turn_id
                    and time.monotonic() < room.until and native_text().room_read_request(words)):
                self.room_ref = room._replace(delivered=False)
            if (previous and previous.delivered and time.monotonic() < previous.until
                    and (previous.source == played_turn_id if self.task_playback_proof
                         else native_text().previous_task_status(words))):
                # The router resolves the fresh, speaker-bound utterance later.
                self.task_ref = previous._replace(delivered=False)

    def _admit_locked(self, turn_id: str) -> None:
        if not self.seen.claim(turn_id):
            raise InactiveTurn()
        self.current = turn_id
        self.expected = None
        self.public_fact = False
        self.reader_identity = None
        self.task_match = None
        self.task_ref = None
        self.room_ref = None
        self.private_task = False


def microphone(hub, payload: Mapping[str, Any], *, client: str = ""):
    sid = payload.get("session_id")
    token = payload.get("turn_token")
    if not isinstance(sid, str) or not isinstance(token, str) or not token.isascii():
        raise InactiveTurn()
    with hub._lock:
        session = hub._codex_sessions.get(sid)
        if client and (not session or session.client_id != client):
            raise InactiveTurn()
        lease = session.bridge_lease if session else None
    if not lease:
        raise InactiveTurn()
    try:
        call = lease.current()
    except RuntimeError:
        raise InactiveTurn() from None
    turns = call.extensions.get("core_turns")
    if call.session_id != sid or not isinstance(turns, CoreTurns) or not secrets.compare_digest(turns.token, token):
        raise InactiveTurn()
    return call, turns


def bind_voice_input(service, response: Mapping[str, Any], client_id: Any) -> None:
    """Prepare a local offer while the admitted wall microphone connects."""
    from eva.operations.voice_speaker_routing import bind_live_call_client, require_live_microphone

    expected = opening = turns = None
    if response.get("task_audio"):
        try:
            call, turns = microphone(service._realtime_hub, response)
        except RuntimeError:
            return
        with turns.lock:
            if turns.opening:
                expected, opening = turns.opening
                turns.opening = None
    try:
        if opening and expected != client_id:
            raise InactiveTurn()
        bind_live_call_client(service, session_id=str(response.get("session_id") or "") or None, client_id=client_id)
        if not turns or response.get("private_pocket") or not native_text().voice_client_id(client_id):
            return
        if turns.server_pcm and turns.bind_speaker_turn and turns.task_enabled:
            from eva.operations.display_stream import warm_reader

            try:
                require_live_microphone(service, call)
                with turns.lock:
                    if (opening and not opening.stop.is_set() and time.monotonic() < opening.bind_until
                            and not turns.reader and not turns.current):
                        opening.parent = (call, turns)
                        turns.reader = opening
                        opening = None
                        return
                warm_reader(service, call, turns)
            except RuntimeError:
                # A concurrent disconnect can revoke the lease during optional warmup.
                return
    finally:
        if opening:
            opening.stop.set()


def _validated_input(service, payload: Mapping[str, Any]):
    from eva.operations.voice_speaker_routing import require_live_microphone

    call, turns = microphone(service._realtime_hub, payload)
    turn_id = payload.get("turn_id")
    words = payload.get("transcript")
    if not isinstance(turn_id, str) or not isinstance(words, str) or not native_text().voice_input_valid(turn_id, words):
        raise InactiveTurn()
    require_live_microphone(service, call)
    return call, turns, turn_id, words


def prepare_voice_audio(service, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Local microphone hints do not authorize any action."""
    from eva.operations.voice_speaker_routing import require_live_microphone

    call, turns = microphone(service._realtime_hub, payload)
    turn_id, sample = payload.get("turn_id"), payload.get("pcm")
    if not isinstance(turn_id, str) or not isinstance(sample, str) or len(sample) > 171000:
        raise InactiveTurn()
    require_live_microphone(service, call)
    if payload.get("task_audio") is True:
        from eva.operations.wall_task_audio import process

        with turns.lock:
            if (not turns.task_enabled or not turn_id.startswith("local_") or len(turn_id) > 128
                    or not turns.server_pcm or not turns.bind_speaker_turn or turn_id in turns.seen):
                raise InactiveTurn()
            turns.task_match = None
            previous = turns.current

        def check_current():
            require_live_microphone(service, call)
            with turns.lock:
                if turns.current != previous or turn_id in turns.seen:
                    raise InactiveTurn()

        def open_reader():
            from eva.operations.display_stream import prepare_task_reader

            check_current()
            prepare_task_reader(service, call, turns, turn_id, previous)

        words = process(service, turns, turn_id, sample, payload.get("offset"), payload.get("final"),
                        open_reader, check_current)
        require_live_microphone(service, call)
        with turns.lock:
            # Only a complete, explicitly named request can use the local
            # read. Context-dependent questions need the final Core turn.
            kind = (native_text().local_voice_read(words)
                    if payload.get("final") is True and words and turns.current == previous else None)
            if kind == "room" and payload.get("local_rooms") is not True:
                kind = None
            matched = kind is not None
            if kind and words:
                turns.task_match = (turn_id, words, time.monotonic() + 4, kind)
            if turns.last_clip and turns.last_clip[1] <= time.monotonic():
                turns.last_clip = None
            needs_reader = matched and turns.last_clip is None
        if needs_reader:
            # Connect a muted reader alongside the speaker check. No words are sent.
            from eva.operations.display_stream import prepare
            prepare(service, call, turns, turn_id, speculative=True)
        result = {"turn_id": turn_id, "matched": matched, "utterance": words if matched else None}
        if kind == "room":
            result["read_kind"] = kind
        return result
    with turns.lock:
        if not turns.local or not turns.seen.audio(turn_id):
            raise InactiveTurn()
    from eva.operations.local_voice_preview import recognize
    from eva.operations.public_computation import compute_public

    words = recognize(sample)
    require_live_microphone(service, call)
    with turns.lock:
        if turn_id in turns.seen:
            raise InactiveTurn()
    return {"turn_id": turn_id, "text": compute_public(words, zone=turns.zone) if words else None}


def prepare_voice_turn(service, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Prepare a silent connection or a public calculation without authorizing playback."""
    from eva.operations.public_computation import preview_public

    if payload.get("warm_reader") is True:
        from eva.operations.display_stream import warm_reader
        from eva.operations.voice_speaker_routing import require_live_microphone

        call, turns = microphone(service._realtime_hub, payload)
        turn_id = payload.get("turn_id")
        if (not turns.server_pcm or not turns.bind_speaker_turn or payload.get("stream_audio") is not True
                or not isinstance(turn_id, str) or not turn_id.startswith("local_")
                or "transcript" in payload or "pcm" in payload):
            raise InactiveTurn()
        require_live_microphone(service, call)
        turns.preview(turn_id)
        warm_reader(service, call, turns, turn_id)
        return {"turn_id": turn_id, "text": None}

    call, turns, turn_id, words = _validated_input(service, payload)
    turns.preview(turn_id)
    text, recognized = preview_public(words, zone=turns.zone)
    if turns.server_audio and payload.get("stream_audio") is True:
        from eva.operations.display_stream import prepare
        # Ordinary Realtime dialogue needs no renderer. A handoff is a
        # transport hint only, never permission to speak or run an action.
        if recognized or payload.get("handoff") is True:
            prepare(service, call, turns, turn_id, speculative=True, preview=text, words=words)
            # No more fragments are needed. A different final answer still
            # replaces any prediction during the independently checked turn.
            return {"turn_id": turn_id, "text": None, "preview_complete": True}
        text = None  # The display must never start a second reader.
    return {"turn_id": turn_id, "text": text}


def read_spoken_task(service, prompt: str, *, task_ref: str | None = None) -> tuple[str | None, str | None]:
    """Read a named local request or refresh that exact result once."""
    from eva.application.work_result_presentation import UNCONFIRMED_WORK
    from eva.operations.appliance_core_reply import PrivateTask
    from eva.operations.appliance_maintenance_status import local_work_read

    payload = {"text": prompt}
    if task_ref:
        payload["task_ref"] = task_ref
    result = local_work_read(
        service.core_base_url, service._secrets_dir() / "dashboard-token",
        "POST", "/internal/v1/dashboard/work/spoken", payload=payload, limit=32768,
    )
    # Only an explicit miss permits ordinary conversation. A timeout or broken
    # response cannot establish whether the task exists or what it did.
    if result == {"text": None} and not task_ref:
        return None, None
    if result and set(result) in ({"text"}, {"text", "task_ref"}):
        text, token = result["text"], result.get("task_ref")
        if isinstance(text, str) and text.strip():
            if token is None:
                return PrivateTask(text), None
            if not task_ref and isinstance(token, str) and re.fullmatch(r"[a-zA-Z0-9_-]{32}", token):
                return PrivateTask(text), token
    return PrivateTask(UNCONFIRMED_WORK), None


def _spoken_read(service, payload):
    """Consume one complete microphone match. No client words, actions or model fallback."""
    from eva.operations.appliance_maintenance_status import local_work_read
    from eva.operations.display_speech import GuestReply, authorize
    from eva.operations.spoken_continuation import note_guest_turn
    from eva.application.task_runtime import engine
    from eva.operations.voice_speaker_routing import (
        _prepare_speaker_turn, guest_observation, require_live_microphone, same_speaker,
    )
    from eva.operations.wall_dashboard import wall_guest

    call, turns = microphone(service._realtime_hub, payload)
    tid = payload.get("turn_id")
    if (not isinstance(tid, str) or not tid.startswith("local_") or "transcript" in payload
            or payload.get("stream_audio") is not True or not turns.server_pcm or not turns.bind_speaker_turn
            or call.session_id not in getattr(service, "_voice_sample_gates", {})):
        raise InactiveTurn()
    require_live_microphone(service, call)
    with turns.lock:
        match = turns.task_match
        if not match or match[0] != tid or match[2] < time.monotonic():
            raise InactiveTurn()
        turns.task_match = None
        previous = turns.current
    words, _ = engine().speaker_text(match[1])
    speaker_turn = f"{call.session_id}:{tid}"
    prompt, audience, member, speaker = _prepare_speaker_turn(service, words, call.session_id, speaker_turn, False)
    room = match[3] == "room"
    guest = audience == "guest"
    miss = {"turn_id": tid, "text": None, "task_miss": True}
    guest_sample = None
    if room and guest:
        # A missing or retired sample also routes as guest. Only a fresh
        # observation for this input can take the early read.
        guest_sample = guest_observation(service, call.session_id, speaker_turn)
        if guest_sample is None:
            return miss
    elif not speaker or audience != "owner" or wall_guest(service, service._load_state()):
        if room:
            return miss
        raise InactiveTurn()
    if room:
        result = local_work_read(
            service.core_base_url, service._secrets_dir() / "dashboard-token",
            "POST", "/internal/v1/dashboard/work/spoken-room",
            payload={"text": words, "audience_mode": audience}, limit=2048,
        )
        text = result["text"] if result and set(result) == {"text"} else None
        if not isinstance(text, str) or not text.strip() or len(text) > 480:
            return miss
        if guest:
            text = GuestReply(text)
        token = None
    else:
        text, token = read_spoken_task(service, prompt)
    if not text:
        # Leave this fresh speaker sample available for the final provider transcript.
        return miss
    require_live_microphone(service, call)
    if guest:
        if guest_observation(service, call.session_id, speaker_turn, claim=True) is not guest_sample:
            raise InactiveTurn()
    elif (wall_guest(service, service._load_state())
          or not same_speaker(service, call.session_id, speaker_turn, speaker, audience, member, claim=True)):
        raise InactiveTurn()
    reference = _TaskReference(token, speaker, tid, time.monotonic() + 300) if token and speaker else None
    with turns.lock:
        if turns.current != previous or match[2] < time.monotonic() or turns.task_match is not None:
            raise InactiveTurn()
        turns._admit_locked(tid)
        if speaker and not guest:
            turns.reader_identity = (audience, str(member or ""), speaker)
        turns.private_task = not room
        turns.task_ref = reference
        if room:
            turns.last_public = None
            if speaker and not guest and (subject := native_text().room_read_subject(words, None)):
                turns.room_ref = _RoomReference(subject, speaker, tid, time.monotonic() + 300)
        # This read is outside the conversation journal. A later pronoun
        # must not jump past it to an older recorded task.
        note_guest_turn(call)
    authorize(turns, tid, text)
    if room:
        out = {"turn_id": tid, "text": str(text), "local_room": True}
        if guest:
            out["guest_reply"] = True
        elif turns.room_ref and turns.room_ref.source == tid:
            out["room_reading"] = True
        return out
    return {"turn_id": tid, "text": text, "task_audio": True}


def submit_voice_turn(service, payload: Mapping[str, Any]) -> dict[str, Any]:
    from eva.operations.appliance_realtime_voice import _CURRENT_CODEX_VOICE_CALL
    from eva.operations.voice_speaker_routing import require_live_microphone

    if "speech_for" in payload:
        raise InactiveTurn()  # Playback is handled separately, never submit it as an action.
    if payload.get("task_audio") is True:
        return _spoken_read(service, payload)
    call, turns, turn_id, words = _validated_input(service, payload)
    turns.admit(turn_id, words=words, played_turn_id=payload.get("played_turn_id"))
    if turns.server_audio and payload.get("stream_audio") is True:
        from eva.operations.display_stream import prepare
        prepare(service, call, turns, turn_id, words=words)
    if turns.bind_speaker_turn:
        from dataclasses import replace
        status = payload.get("speaker_check")
        # Fixed client diagnostics only. Never use a client claim for authorization.
        if isinstance(status, str) and status in ("displaced", "empty", "short", "quiet", "steady", "submitted"):
            print(f"Eva wall speaker input={status}", flush=True)
        call = replace(call, speaker_turn=f"{call.session_id}:{turn_id}",
                       show_on_wall=turns.server_audio and payload.get("show_on_wall") is True)
    context = _CURRENT_CODEX_VOICE_CALL.set(call)
    try:
        text, topic = words.strip(), None
        with turns.lock:
            if turns.current != turn_id:
                raise InactiveTurn()
            prior, turns.last_public = turns.last_public, None
        if (turns.server_audio and not getattr(call, "show_on_wall", False)
                and not native_text().room_read_request(text)):
            try:
                today = datetime.now(ZoneInfo(turns.zone or "Europe/Amsterdam")).date()
                text, topic = wall_followup(text, prior[0] if prior and time.monotonic() < prior[1] else None, today)
            except (ValueError, KeyError):
                pass
        reply = service._execute_codex_voice_delegation(text)
        require_live_microphone(service, call)
        if turns.server_audio:
            from eva.operations.display_speech import GuestReply, WallReply, authorize
            from eva.operations.appliance_core_reply import PrivateTask, PublicFact
            from eva.operations.voice_speaker_routing import InconclusiveVoice
            authorize(turns, turn_id, reply)
            with turns.lock:
                if turns.room_ref and turns.room_ref.source == turn_id:
                    return {"turn_id": turn_id, "text": str(reply), "room_reading": True}
            if isinstance(reply, InconclusiveVoice) and prior:
                # Restore only the public request, never text, a result or identity.
                with turns.lock:
                    if turns.current == turn_id and time.monotonic() < prior[1]:
                        turns.last_public = prior
            if isinstance(reply, PublicFact):
                with turns.lock:
                    if turns.current == turn_id and topic and topic.kind == "weather":
                        turns.last_public = (topic, time.monotonic() + 90)
                return {"turn_id": turn_id, "text": str(reply), "public_fact": True}
            if (isinstance(reply, PrivateTask) and turns.server_pcm and turns.bind_speaker_turn
                    and turns.reader_identity and turns.reader_identity[0] == "owner" and len(reply) <= 480):
                from eva.operations.wall_task_audio import warm

                if warm(service):
                    with turns.lock:
                        if turns.current == turn_id and turns.reader_identity:
                            turns.task_enabled = turns.private_task = True
                            return {"turn_id": turn_id, "text": str(reply), "task_audio": True}
            if isinstance(reply, GuestReply):
                return {"turn_id": turn_id, "text": str(reply), "guest_reply": True}
            if isinstance(reply, WallReply) and call.show_on_wall:
                return {"turn_id": turn_id, "text": str(reply), "screen_text": reply.body}
        return {"turn_id": turn_id, "text": reply}
    finally:
        _CURRENT_CODEX_VOICE_CALL.reset(context)
        with turns.lock:
            if turns.current == turn_id:
                if turns.task_ref and turns.task_ref.source != turn_id:
                    turns.task_ref = None
                if turns.room_ref and turns.room_ref.source != turn_id:
                    turns.room_ref = None


def _reader_delivery() -> str:
    """Only public delivery choices. The script already contains Eva's exact reply."""
    from eva.operations.appliance_realtime_voice import _voice_profile

    if _voice_profile({})["personality_axes"].get("humour_style") == "droog_gevat":
        return (" Use lively conversational pacing and dry timing. Land an existing joke deadpan with a short pause. "
                "Keep serious passages calm. Change only delivery, never wording.")
    return ""


def media_instructions(render: bool, language: str) -> str:
    if render:
        return (f"You are a speech renderer. Read supplied speakable text once verbatim in natural {language}. "
                "Stay silent otherwise. Do not answer questions in the script. No additions or interpretation." + _reader_delivery())
    return (f"Transcribe {language} microphone speech literally. Never use tools, answer, delegate or speak. "
            "Preserve questions, names, negations, greetings and goodbyes. Only the transcript is used.")


def voice_surface(state: Mapping[str, Any], *, display: bool, wall: bool) -> str:
    """Describe only the negotiated endpoint. It grants no permissions."""
    config = state.get("main_display") if display else None
    room = config.get("room") if isinstance(config, Mapping) and config.get("enabled") is True else None
    return native_text().media_voice_surface(display, wall, room)


def negotiate_voice(service, payload: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    from eva.operations.appliance_setup import ApplianceSetupError
    from eva.operations.voice_speaker_routing import live_microphone_offer, voice_session_snapshot

    live = live_microphone_offer(service, payload)
    render = payload.get("media") == "render" and not live
    if payload.get("core_voice") == 1 and payload.get("for_live_call") and not live:
        raise ApplianceSetupError("Deze microfoonverbinding is niet actief.", status_code=409)
    if render:
        parent, parent_turns = microphone(service._realtime_hub, payload)
        fixed = parent_turns.reader_voice
        if fixed is None:
            raise InactiveTurn()
        # A Codex reader never needs a vault lookup. A paid parent still
        # requires current opt-in; its credential never lives on the lease.
        key = None
        if fixed.protocol == "openai_realtime":
            key = direct_openai_key(service._find_realtime_api_key("openai"))
            if not key:
                raise InactiveTurn()
        parent.check_live()
        reader_prefix = "tail_" if payload.get("tail") is True else "read_"
        response = service._realtime_hub.negotiate_openai_or_codex_webrtc(
            offer_sdp=str(payload.get("offer_sdp") or ""), model=fixed.requested_model,
            voice=fixed.voice, stage_snapshot={"household": {
                "guest_mode_active": True, "language": fixed.language}},
            openai_api_key=key, codex_lease_path=service.runtime_root / "model-lease" / "auth.json",
            codex_fallback_auth_path=service.codex_auth_file, media="render",
            client_id=reader_prefix + parent.session_id,
        )
        if (response.get("protocol") != fixed.protocol or response.get("model", fixed.resolved_model) != fixed.resolved_model
                or response.get("voice", fixed.voice) != fixed.voice):
            if response.get("session_id"):
                service._realtime_hub.stop_session(response["session_id"])
            raise InactiveTurn()
        return False, response
    state = service._load_state()
    choice = live_choice(state)
    dialogue = live and payload.get("direct_dialogue") is True and payload.get("core_voice") == 1
    if live:
        from eva.operations.wall_gemini import MODEL, negotiate
        gemini = choice["model"] == MODEL
        if gemini != str(payload.get("model", "")).startswith("gemini") or (gemini and not dialogue):
            raise ApplianceSetupError("Het spraakmodel is gewijzigd. Open een nieuw gesprek.", status_code=409)
        if gemini:
            return True, negotiate(service, payload, state, choice["voice"])
    local = False
    if live and not dialogue and payload.get("local_preview") is True:
        from eva.operations.local_voice_preview import warm
        local = warm()
    if live:
        service._record_active_voice_client(payload.get("client_id"))
    offer_sdp = str(payload.get("offer_sdp") or "")
    rt_cfg = state.get("realtime_voice") if isinstance(state.get("realtime_voice"), Mapping) else {}
    req_model = str(payload.get("model") or rt_cfg.get("model") or "gpt-realtime-2.1")
    if req_model not in {"gpt-realtime-2.1", "gpt-realtime-2.1-mini"}:
        req_model = "gpt-realtime-2.1"
    req_voice = str(payload.get("voice") or rt_cfg.get("voice") or "marin")
    if live and rt_cfg:
        req_model, req_voice = choice["model"], choice["voice"]
    snap = voice_session_snapshot(service, state, None)
    display = task_audio = False
    surface = ""
    if dialogue:
        wall = payload.get("bind_speaker_turn") is True
        if wall and payload.get("display_audio") is True:
            from eva.operations.display_speech import configured
            display = configured()
            if display and payload.get("display_pcm") is True:
                # The local recognizers can load while the input peer negotiates.
                from eva.operations.wall_task_audio import warm

                task_audio = warm(service)
        surface = voice_surface(state, display=display, wall=wall)
        snap = {**snap, "direct_dialogue": True, "voice_surface": surface}
    mode = "input" if live else "script"
    lease_path = service.runtime_root / "model-lease" / "auth.json"
    key = service._find_realtime_api_key("openai")
    client = native_text().voice_client_id(payload.get("client_id")) if task_audio and not direct_openai_key(key) else ""
    opening = None
    if client:
        from eva.operations.display_stream import start_local_offer
        opening = start_local_offer(service)
    try:
        response = service._realtime_hub.negotiate_openai_or_codex_webrtc(
            offer_sdp=offer_sdp, model=req_model, voice=req_voice, stage_snapshot=snap,
            openai_api_key=key, codex_lease_path=lease_path,
            codex_fallback_auth_path=service.codex_auth_file,
            media=mode, task_audio=bool(client),
            client_id=str(payload.get("client_id") or "").strip() or None,
        )
        if live and response.get("media") == "input" and payload.get("core_voice") != 1:
            service._realtime_hub.stop_session(response["session_id"])
            raise ApplianceSetupError("Vernieuw het scherm voor de verbinding met Eva.", status_code=409)
        if not (live and response.get("media") == "input"
                and response.get("protocol") in {"codex_v3", "openai_realtime"}):
            return live, response
        _, turns = microphone(service._realtime_hub, response, client=client)
        with turns.lock:
            if client and (turns.reader_voice or turns.opening or turns.reader or turns.current):
                raise InactiveTurn()
            fixed = turns.reader_voice = _ReaderVoice(
                response["protocol"], req_model, response.get("model", req_model),
                response.get("voice", req_voice), str((state.get("profile") or {}).get("language") or "nl-NL"),
            )
            if opening and fixed.protocol == "codex_v3":
                # Never put the offer in the public response. Expire it even
                # if the request is cancelled before bind_voice_input runs.
                opening.bind_until = min(opening.bind_until, time.monotonic() + 1)
                turns.opening = (client, opening)
                opening = None
    finally:
        if opening:
            opening.stop.set()
    if fixed.protocol == "codex_v3":
        zone = (state.get("profile") or {}).get("time_zone")
        turns.zone = zone if isinstance(zone, str) else None
        if dialogue:
            turns.bind_speaker_turn = payload.get("bind_speaker_turn") is True
            response["direct_dialogue"] = True
            turns.surface = surface
            if display:
                turns.server_audio = True
                turns.render_scope = (fixed.resolved_model, fixed.voice, fixed.language,
                                      str(payload.get("client_id") or "")[:128], _reader_delivery())
                response["display_audio"] = True
                response["room_read_pattern"] = native_text().room_read_pattern()
                if payload.get("display_pcm") is True:
                    turns.server_pcm = True
                    response["display_pcm"] = True
                    if payload.get("task_playback_proof") is True:
                        turns.task_playback_proof = response["task_playback_proof"] = True
                    response["task_status_pattern"] = native_text().task_status_pattern()
                    if task_audio:
                        turns.task_enabled = True
                        response["task_audio"] = True
                response["stream_preview"] = True
            return live, response
        response["prepare_voice"] = True
        if local:
            turns.local = True
            response["prepare_audio"] = True
    return live, response
