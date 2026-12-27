"""One foreground execution per device and speaker, never per shared substring."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import re
from threading import Event, Lock
from time import monotonic
from typing import Any

_WAIT_SECONDS = 75.0
_REPLAY_SECONDS = 14.0
_Key = tuple[str, ...]


@dataclass
class _Pending:
    done: Event = field(default_factory=Event)
    result: dict[str, Any] | None = None


def _uncertain() -> dict[str, Any]:
    return {"ok": False, "coalesced_duplicate": True, "applied_changes": [],
            "reply_text": "Ik heb nog geen bevestiging. Ik heb dit niet opnieuw uitgevoerd."}


class StageTurns:
    def __init__(self) -> None:
        self.lock = Lock()
        self.pending: dict[_Key, _Pending] = {}
        self.recent: dict[_Key, tuple[float, dict[str, Any]]] = {}

    def execute(self, key: _Key, voice: bool, run: Callable[[], dict[str, Any]],
                valid: Callable[[], bool], *, shared: bool) -> dict[str, Any]:
        with self.lock:
            now = monotonic()
            self.recent = {k: v for k, v in self.recent.items() if now - v[0] < _REPLAY_SECONDS}
            cached = self.recent.get(key) if voice else None
            slot = self.pending.get(key)
            leader = slot is None and cached is None
            if leader:
                slot = self.pending[key] = _Pending()
        if cached is not None:
            return dict(cached[1], coalesced_duplicate=True) if valid() else _uncertain()
        assert slot is not None
        if not leader:
            if slot.done.wait(_WAIT_SECONDS) and slot.result is not None and valid():
                return dict(slot.result, coalesced_duplicate=True)
            return _uncertain()
        try:
            result = run()
            slot.result = result if not shared or valid() else _uncertain()
            return slot.result
        finally:
            with self.lock:
                # A wait timeout or lost receipt is never permission to send again.
                if voice:
                    if len(self.recent) >= 16:
                        self.recent.pop(next(iter(self.recent)))
                    self.recent[key] = (monotonic(), slot.result or _uncertain())
                self.pending.pop(key, None)
                slot.done.set()


def dispatch_once(
    service: Any, payload: Mapping[str, Any], text: str, origin: str | None,
    invoke: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    bound = dict(payload)

    def run() -> dict[str, Any]:
        if invoke is not None:
            return invoke(bound)
        return service._handle_living_turn_inner(bound, base_origin=origin)

    special = not text or text.startswith("/") or any(payload.get(k) for k in (
        "preset_id", "complete_awakening", "enroll_voice", "audio_pcm_b64",
    ))
    channel = str(payload.get("channel") or "").casefold()
    voice = any(kind in channel for kind in ("live", "spraak", "voice"))
    client = str(payload.get("client_id") or "")
    hint = payload.get("speaker_match")
    if special and hint is None:
        return run()
    if hint is not None and not isinstance(hint, Mapping):
        return service._guest_stage_reply(dict(payload, speaker_match={"status": "unknown_voice"}), text)
    shared = voice or "wand" in channel or isinstance(hint, Mapping)

    def audience(*, bind: bool = False):
        speaker = hint
        if shared:
            observed = service._recent_live_speaker_match(max_age_s=28.0)
            if isinstance(observed, Mapping):
                if str(observed.get("client_id") or "") != client:
                    return None
                if isinstance(hint, Mapping) and hint.get("member_id") != observed.get("member_id"):
                    return None
                speaker = observed
                if bind:
                    bound["speaker_match"] = dict(observed)
            elif isinstance(hint, Mapping):
                return None
        status = str(speaker.get("status") or "") if isinstance(speaker, Mapping) else ""
        member = str(speaker.get("member_id") or "") if isinstance(speaker, Mapping) else ""
        if isinstance(speaker, Mapping) and (
            status != "household_voice_candidate" or not member or speaker.get("matched") is False
        ):
            return None
        return status, member

    if not shared and invoke is not None:
        # Typed private turns have their own authority, never the last mic's.
        bound.pop("speaker_match", None)
    scope = audience(bind=True)
    if scope is None:
        return service._guest_stage_reply(dict(payload, speaker_match={"status": "unknown_voice"}), text)
    if special:
        return run()
    # Legacy clients send the same spoken command twice, with an urgency suffix
    # on the later transcript. Never strip numbers, negations, targets or quotes.
    statement = re.sub(r"(?i)\s+nu meteen[.!]?$", "", text) if voice else text
    key = ("voice" if voice else channel, client, origin or "", *scope,
           str(bool(payload.get("_voice_fast_only"))), statement)

    def valid() -> bool:
        return (not shared or audience() == scope) and not service._stage_guest(bound)

    return service._stage_turns.execute(key, voice, run, valid, shared=shared)
