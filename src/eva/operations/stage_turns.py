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
        # Only the last uninterrupted command can be a transcript redelivery.
        self.recent: tuple[_Key, float, dict[str, Any]] | None = None
        self.latest: _Pending | None = None

    def interrupt(self) -> None:
        with self.lock:
            self.latest = self.recent = None

    def execute(self, key: _Key, voice: bool, run: Callable[[], dict[str, Any]],
                valid: Callable[[], bool], *, shared: bool) -> dict[str, Any]:
        with self.lock:
            now = monotonic()
            cached = self.recent
            if cached and (not voice or cached[0] != key or now - cached[1] >= _REPLAY_SECONDS):
                self.recent = cached = None
            slot = self.pending.get(key)
            leader = slot is None and cached is None
            if leader:
                self.latest = slot = self.pending[key] = _Pending()
        if cached is not None:
            return dict(cached[2], coalesced_duplicate=True) if valid() else _uncertain()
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
                if self.latest is slot:
                    self.latest = None
                    if voice:
                        self.recent = (key, monotonic(), slot.result or _uncertain())
                self.pending.pop(key, None)
                slot.done.set()


@dataclass(frozen=True)
class StageAudience:
    mode: str
    principal: str | None = None
    speaker: dict[str, Any] | None = field(default=None, compare=False)
    member: str = ""
    epoch: float = 0.0


def stage_shielded(service: Any) -> bool:
    from eva.bootstrap.calm_escalation_runtime import is_guest_mode_active
    from eva.operations.personal_calendar_routes import guest_state_blocks_private_view

    return guest_state_blocks_private_view(service._load_state()) or is_guest_mode_active(
        service._model_providers_dir(), service.runtime_root,
    )


def stage_audience(service: Any, payload: Mapping[str, Any]) -> StageAudience:
    """Bind the audience to a current observation. Never promote a browser hint."""
    from eva.operations.voice_speaker_routing import _unresolved_probe

    guest = StageAudience("guest")
    if stage_shielded(service):
        return guest
    channel = str(payload.get("channel") or "").casefold()
    hint = payload.get("speaker_match")
    shared = hint is not None or any(word in channel for word in ("live", "spraak", "voice", "wand"))
    if not shared:
        return StageAudience("owner")
    if hint is not None and (not isinstance(hint, Mapping)
            or hint.get("status") != "household_voice_candidate" or hint.get("matched") is False):
        return guest
    epoch = getattr(service, "_latest_live_speaker_started_at", 0.0)
    observed = service._recent_live_speaker_match(max_age_s=28.0)
    if "wand" in channel and hint is None and observed is not None:
        return guest
    if _unresolved_probe(service):
        return guest
    if hint is not None and (not observed or hint.get("member_id") != observed.get("member_id")):
        return guest
    client = str(payload.get("client_id") or "")
    # Older local dashboards send no device ID. Without any biometric
    # profiles, their paired session remains the source of authority.
    mode, principal = service._resolve_living_turn_audience(
        observed, guest_mode_active=False, shared_wall=True,
        required_client=client if client or observed is not None else None,
    )
    if mode == "guest" or _unresolved_probe(service) or epoch != getattr(service, "_latest_live_speaker_started_at", 0.0):
        return guest
    return StageAudience(mode, principal, dict(observed) if observed else None,
                         str((observed or {}).get("member_id") or ""), epoch)


def dispatch_once(
    service: Any, payload: Mapping[str, Any], text: str, origin: str | None,
    invoke: Callable[[Mapping[str, Any], StageAudience], dict[str, Any]] | None = None,
    *, audience: StageAudience | None = None,
) -> dict[str, Any]:
    scope = audience or stage_audience(service, payload)
    if scope.mode == "guest":
        service._stage_turns.interrupt()
        return service._guest_stage_reply(payload, text)
    bound = dict(payload)
    bound.pop("speaker_match", None)
    if scope.speaker is not None:
        bound["speaker_match"] = scope.speaker

    def run() -> dict[str, Any]:
        if invoke is not None:
            return invoke(bound, scope)
        return service._handle_living_turn_inner(bound, base_origin=origin)

    if not text or text.startswith("/") or any(payload.get(k) for k in (
        "preset_id", "complete_awakening", "enroll_voice", "audio_pcm_b64",
    )):
        service._stage_turns.interrupt()
        result = run()
        if scope.speaker is not None and payload.get("audio_pcm_b64") and stage_audience(service, bound) != scope:
            return _uncertain()
        return result
    channel = str(payload.get("channel") or "").casefold()
    voice = any(kind in channel for kind in ("live", "spraak", "voice"))
    shared = voice or "wand" in channel or scope.speaker is not None
    # Legacy clients send the same spoken command twice, with an urgency suffix
    # on the later transcript. Never strip numbers, negations, targets or quotes.
    statement = re.sub(r"(?i)\s+nu meteen[.!]?$", "", text) if voice else text
    key = ("voice" if voice else channel, str(payload.get("client_id") or ""), origin or "",
           scope.mode, scope.principal or "", scope.member, str(scope.epoch),
           str(bool(payload.get("_voice_fast_only"))), statement)

    def valid() -> bool:
        return stage_audience(service, bound) == scope

    return service._stage_turns.execute(key, voice, run, valid, shared=shared)
