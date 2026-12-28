"""Voice-verified speaker routing for shared wall live calls (#191, #216)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException
import math
import os
import re
import threading
import time
from typing import Any

from eva.application import task_runtime
from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir

_SPEAKER_STATE_LOCK = threading.Lock()
_SPEAKER_CHANGED = threading.Condition(_SPEAKER_STATE_LOCK)
_FIRST_SAMPLE_GRACE_S = 0.45
_FIRST_PROBE_WAIT_S = 1.15
_SPEAKER_PROBE_SEM = threading.BoundedSemaphore(2)
_MAX_CALL_BINDINGS = 64
_DEFAULT_SHARED_VOICE_TTL_S = 35.0
_WAKE_HANDOFF_TTL_S = 8.0
_VOICE_DEDUP_LOCK = threading.Lock()
_VOICE_DEDUP_WINDOW_S = 6.0
_VOICE_DEDUP_MAX_ENTRIES = 32


@dataclass(slots=True)
class _SampleGate:
    # Only a transient synchronization token and monotonic clock. No identity,
    # audio or conversation content survives in the per-call admission gate.
    observed: threading.Event | None = None
    required_since: float = -1.0
    confirmed_at: float = -1.0
    claimed_at: float = -1.0
    untagged_since: float = -1.0
    inconclusive: set[str] = field(default_factory=set)
    retired: set[str] = field(default_factory=set)
    saturated: bool = False

    def reject_input(self, turn: str) -> None:
        # Match the call's 512-input limit. If a broken client publishes
        # more probes than turns, require a new lease rather than evicting.
        if len(self.inconclusive) >= 512 and turn not in self.inconclusive:
            self.saturated = True
        else:
            self.inconclusive.add(turn)


class _SpeakerProbe(threading.Event):
    def __init__(self) -> None:
        super().__init__()
        self.probe_started_at = time.monotonic()


def _pending_probe(service) -> threading.Event | None:
    event = getattr(service, "_voice_check_inflight", None)
    return event if isinstance(event, threading.Event) and not event.is_set() else None


def _unresolved_probe(service) -> bool:
    # A newer inconclusive check leaves the previous record intact for
    # diagnostics. It cannot confer access, even if it ended before dispatch.
    return (_pending_probe(service) is not None
            or getattr(service, "_voice_latest_probe_start", 0.0)
            > getattr(service, "_latest_live_speaker_started_at", 0.0))


def recent_live_speaker_match(service: Any, max_age_s: float) -> dict[str, Any] | None:
    inflight = getattr(service, "_voice_check_inflight", None)
    if isinstance(inflight, threading.Event) and not inflight.wait(timeout=0.35):
        return None
    rec = getattr(service, "_latest_live_speaker_match", None)
    if not isinstance(rec, tuple) or len(rec) != 2:
        return None
    stamp, match = rec
    if not isinstance(stamp, (float, int)) or not task_runtime.engine().speaker_fresh(stamp, time.monotonic(), max_age_s):
        return None
    if not isinstance(match, dict) or match.get("status") not in {"household_voice_candidate", "unknown_voice"}:
        return None
    # Never use the earlier result if another probe overtook the one we waited for.
    current = getattr(service, "_voice_check_inflight", None)
    if ((current is not None and current is not inflight) or _unresolved_probe(service)
            or rec is not getattr(service, "_latest_live_speaker_match", None)):
        return None
    return dict(match)


def sanitize_speaker_display_name(raw: Any) -> str:
    """Strip prompt-control characters and cap length for speaker names in prompts/logs."""
    cleaned = re.sub(r"[^\w\s-]", "", str(raw or ""), flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()[:40]


def _clean_client_id(raw: Any) -> str:
    return raw if isinstance(raw, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", raw) else ""


def _safe_similarity_pct(speaker_match: Mapping[str, Any]) -> int:
    """Extract a `[0, 100]` similarity percentage without treating `0` as falsy."""
    raw_pct = speaker_match.get("similarity_pct")
    if raw_pct is not None and not isinstance(raw_pct, bool):
        try:
            return max(0, min(100, int(raw_pct)))
        except (TypeError, ValueError):
            pass
    raw_ppm = speaker_match.get("similarity_ppm")
    if raw_ppm is not None and not isinstance(raw_ppm, bool):
        try:
            return max(0, min(100, round(int(raw_ppm) / 10_000)))
        except (TypeError, ValueError):
            pass
    return 0


def begin_speaker_probe(service) -> tuple[threading.Event, float]:
    with _SPEAKER_CHANGED:
        event = _SpeakerProbe()
        service._voice_latest_probe_start = event.probe_started_at
        service._voice_check_inflight = event
        _SPEAKER_CHANGED.notify_all()
        return event, event.probe_started_at


def finish_speaker_probe(service, event: threading.Event) -> None:
    with _SPEAKER_CHANGED:
        event.set()
        if getattr(service, "_voice_check_inflight", None) is event:
            service._voice_check_inflight = None
        _SPEAKER_CHANGED.notify_all()


def record_live_speaker_match(
    service: Any,
    match: Mapping[str, Any],
    *,
    started_at: float,
    client_id: Any = None,
    speaker_turn: Any = None,
) -> bool:
    """Thread-safe, start-time-ordered speaker match update (prevents older probes clobbering newer)."""
    silent = match.get("status") == "no_speech"
    if not silent and match.get("status") not in {"household_voice_candidate", "unknown_voice"}:
        return False
    cid = _clean_client_id(client_id)
    stored = dict(match)
    stored.pop("client_id", None)
    if cid:
        stored["client_id"] = cid
    with _SPEAKER_STATE_LOCK:
        prev_started = float(getattr(service, "_latest_live_speaker_started_at", 0.0) or 0.0)
        sid, _, turn = speaker_turn.partition(":") if isinstance(speaker_turn, str) else ("", "", "")
        previous = getattr(service, "_latest_live_speaker_match", None)
        prior_turn = getattr(service, "_latest_live_speaker_turn", None) or ""
        gate = getattr(service, "_voice_sample_gates", {}).get(sid)
        bound = (
            cid and sid and turn and len(speaker_turn) <= 256
            and gate is not None and speaker_turn not in gate.retired
            and getattr(service, "_voice_call_client_bindings", {}).get(sid) == cid
        )

        # A tagged result cannot be reinterpreted as an unbound wake sample
        # after teardown, on a different device, or after its input was retired.
        if speaker_turn is not None and not bound and match.get("status") == "household_voice_candidate":
            return False
        # Only the time of a positive observation survives uncertainty.
        # Silence and household ties never renew the window or carry a name.
        now = time.monotonic()
        kind = 0
        if silent:
            kind = 3
        elif match.get("status") == "unknown_voice":
            if match.get("reason") == "ambiguous_household":
                kind = 2
        elif match.get("matched") is not False and match.get("member_id"):
            kind = 1
        decision = task_runtime.engine().publication(
            started_at, prev_started, getattr(service, "_voice_latest_probe_start", 0.0), now,
            gate.confirmed_at if gate else -1., _DEFAULT_SHARED_VOICE_TTL_S, kind, bool(bound),
            bool(previous and prior_turn.startswith(sid + ":") and previous[1].get("client_id") == cid),
            prior_turn == speaker_turn,
        )
        if decision in ("ignore", "cancel"):
            if decision == "cancel" and gate is not None:
                gate.reject_input(speaker_turn)
                _SPEAKER_CHANGED.notify_all()
            return False
        ambiguous = decision in ("hold", "quiet")
        if bound and gate is not None:
            if decision != "hold":
                gate.confirmed_at = now if decision == "confirm" else -1.
            if ambiguous:
                gate.reject_input(speaker_turn)
            else:
                gate.inconclusive.discard(speaker_turn)
        service._latest_live_speaker_started_at = started_at
        try:
            commit = getattr(match, "commit_presence", None)
            if ambiguous:
                from eva.application.holostage import HoloStageManager
                stored = {"status": "unverified", "client_id": cid}
                HoloStageManager(service._model_providers_dir()).biometrics.apply_voice_match(stored)
            elif callable(commit):
                commit()
        except Exception:
            # Keep the new ordering barrier. An earlier success cannot restore
            # access when publication of the latest privacy state failed.
            service._latest_live_speaker_match = None
            service._latest_live_speaker_client_id = ""
            _SPEAKER_CHANGED.notify_all()
            return False
        service._latest_live_speaker_match = (time.monotonic(), stored)
        service._latest_live_speaker_client_id = cid
        service._latest_live_speaker_turn = speaker_turn if isinstance(speaker_turn, str) and len(speaker_turn) <= 256 else None
        _SPEAKER_CHANGED.notify_all()
    if ambiguous:
        return False
    if cid:
        service._record_active_voice_client(cid)
    return True


def wall_monitor_result(service, match, bound):
    """Report only a fixed status and disclose the speaker only after the guest check."""
    if match.get("status") == "household_voice_candidate" and service._stage_guest(
            {"channel": "Wandscherm", "speaker_match": match}):
        match = {"status": "unknown_voice", "reason": "guest_shield"}
    if bound:
        status = match.get("status")
        code = status if status in ("household_voice_candidate", "unknown_voice", "no_speech", "superseded") else "unavailable"
        detail = ""
        if code == "unknown_voice":
            reason = match.get("reason")
            detail = " reason=" + (reason if reason in ("guest_shield", "f0_pitch_mismatch") else "no_confident_match")
        if code == "no_speech":
            reason = match.get("reason")
            if reason in ("silero_vad_no_speech", "non_speech_ambient_audio", "insufficient_voiced_audio"):
                detail = f" reason={reason}"
        print(f"Eva wall speaker check result={code}{detail}", flush=True)
    keys = ("status", "member_id", "display_name", "similarity_pct")
    return {"ok": True, "match": {k: match[k] for k in keys if k in match}}


def clear_live_speaker_match(service: Any, *, session_id: str | None = None) -> None:
    """Clear live speaker identity on call end so the next speaker never inherits previous rights."""
    with _SPEAKER_STATE_LOCK:
        if (session_id and session_id.startswith("rt_gem_")
                and session_id not in getattr(service, "_voice_call_client_bindings", {})):
            return  # The paired stop request and websocket teardown can race.
        # Closing another microphone must not erase a newer, fully bound
        # measurement on a still-live call. Unbound and pending states fail closed.
        bindings = getattr(service, "_voice_call_client_bindings", {})
        other, _, turn = (getattr(service, "_latest_live_speaker_turn", None) or "").partition(":")
        client = getattr(service, "_latest_live_speaker_client_id", "")
        if not (session_id and client and other and turn and session_id != other and isinstance(bindings, dict)
                and bindings.get(other) == client and not _unresolved_probe(service)):
            service._latest_live_speaker_started_at = time.monotonic()
            service._latest_live_speaker_match = None
            service._latest_live_speaker_client_id = ""
            service._latest_live_speaker_turn = None
        for table in ("_voice_call_client_bindings", "_voice_sample_gates"):
            entries = getattr(service, table, None)
            if isinstance(entries, dict):
                if session_id:
                    entries.pop(session_id, None)
                else:
                    entries.clear()
        _SPEAKER_CHANGED.notify_all()


def live_microphone_offer(service: Any, payload: Mapping[str, Any]) -> bool:
    """Open the allow-list before negotiation. Output-only workers never enter it."""
    with _SPEAKER_STATE_LOCK:
        if not hasattr(service, "_voice_call_client_bindings"):
            service._voice_call_client_bindings = {}
    offer = payload.get("offer_sdp")
    if payload.get("for_live_call") is not True or not isinstance(offer, str) or offer.splitlines()[:1] != ["v=0"]:
        return False
    # SDP is only a negative signal. It cannot grant an audience or a lease.
    sections = re.split(r"(?m)^m=", offer)
    def direction(section, default):
        found = re.findall(r"(?m)^a=(recvonly|inactive|sendrecv|sendonly)\r?$", section)
        return found[-1] if found else default
    default = direction(sections[0], "sendrecv")
    return any(
        re.match(r"audio [1-9][0-9]* ", section)
        and direction(section, default) in {"sendrecv", "sendonly"}
        for section in sections[1:])


def require_live_microphone(service, call):
    """Check lease and the server's admission, including after any wait."""
    call.check_live()
    with _SPEAKER_STATE_LOCK:
        # Standalone loopback bridges have their own lease and no WebRTC hub
        # negotiation. A hub starts its registry before activating any worker.
        bindings = getattr(service, "_voice_call_client_bindings", None)
        if not call.session_id or (bindings is not None and call.session_id not in bindings):
            raise RuntimeError("no live microphone session")


def bind_live_call_client(service: Any, *, session_id: str | None, client_id: Any) -> None:
    """Bind the negotiated session. A missing client ID grants no speaker identity."""
    cid = _clean_client_id(client_id)
    with _SPEAKER_STATE_LOCK:
        now_m = time.monotonic()
        replacing = False
        if session_id:
            bindings = getattr(service, "_voice_call_client_bindings", None)
            if not isinstance(bindings, dict):
                bindings = service._voice_call_client_bindings = {}
            gates = getattr(service, "_voice_sample_gates", None)
            if not isinstance(gates, dict):
                gates = service._voice_sample_gates = {}
            replacing = session_id in bindings
            if not replacing and len(bindings) >= _MAX_CALL_BINDINGS:
                oldest = next(iter(bindings))
                bindings.pop(oldest)
                gates.pop(oldest, None)
            bindings[session_id] = cid
            gates[session_id] = _SampleGate(required_since=now_m if replacing else -1.)
            _SPEAKER_CHANGED.notify_all()
        rec = getattr(service, "_latest_live_speaker_match", None)
        last_cid = str(getattr(service, "_latest_live_speaker_client_id", "") or "")
        keep_wake_handoff = (
            isinstance(rec, tuple)
            and len(rec) == 2
            and bool(cid)
            and last_cid == cid
            and not replacing and not getattr(service, "_latest_live_speaker_turn", None)
            and 0 <= now_m - float(rec[0]) <= _WAKE_HANDOFF_TTL_S
        )
        if not keep_wake_handoff:
            # A same-device probe may already be running. Preserve the last
            # result/stop barrier; never reinstate a pre-stop or stale check.
            service._latest_live_speaker_started_at = max(
                getattr(service, "_latest_live_speaker_started_at", 0.0),
                now_m - _WAKE_HANDOFF_TTL_S if cid and not replacing else now_m)
            service._latest_live_speaker_match = None
            service._latest_live_speaker_client_id = ""
            service._latest_live_speaker_turn = None


def finish_speaker_turn(service: Any, session_id: str | None, *, input_id: str | None = None) -> None:
    """Retire even an unused sample after a locally answered or public question."""
    if not session_id:
        return
    with _SPEAKER_CHANGED:
        gate = getattr(service, "_voice_sample_gates", {}).get(session_id)
        if gate is not None:
            # A late end for A must never retire B's fresh measurement.
            # Only exact-bound requests consult this set. Untagged callers
            # still have to clear the original time barrier.
            if input_id:
                gate.inconclusive.discard(f"{session_id}:{input_id}")
            if input_id and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", input_id) and len(gate.retired) < 512:
                gate.retired.add(f"{session_id}:{input_id}")
                gate.untagged_since = time.monotonic()
            else:
                gate.required_since = time.monotonic()
            _SPEAKER_CHANGED.notify_all()


def _sample_unavailable(service: Any, session_id: str | None, *, claim: bool = False, speaker_turn=None) -> str | float | None:
    """Bound each delegation's wait for input and for verification independently."""

    with _SPEAKER_CHANGED:
        gates = getattr(service, "_voice_sample_gates", {})
        bindings = getattr(service, "_voice_call_client_bindings", {})
        if not session_id or session_id not in gates:
            return None
        cid, gate = bindings.get(session_id), gates[session_id]
        deadline = time.monotonic() + _FIRST_SAMPLE_GRACE_S
        waiting = False
        while cid and bindings.get(session_id) == cid and gates.get(session_id) is gate:
            if speaker_turn is not None and speaker_turn in gate.retired:
                return "turn_retired"
            if speaker_turn is None:
                gate.required_since = max(gate.required_since, gate.untagged_since)
            probe = _pending_probe(service)
            if gate.saturated or (probe is None and speaker_turn in gate.inconclusive):
                return "inconclusive"
            latest = getattr(service, "_latest_live_speaker_started_at", 0.0)
            source = getattr(service, "_latest_live_speaker_client_id", "")
            if probe is not None:
                if gate.observed is not probe:
                    # An inconclusive or timed-out check must not reinstate the
                    # previous speaker. Legacy callers lack a probe timestamp.
                    stamp = getattr(probe, "probe_started_at", math.nextafter(latest, math.inf))
                    gate.required_since = max(gate.required_since, stamp)
                    gate.observed = probe
                if not waiting:
                    deadline = time.monotonic() + _FIRST_PROBE_WAIT_S
                    waiting = True
            remaining = deadline - time.monotonic()
            decision = task_runtime.engine().sample_decision(
                latest, gate.required_since, gate.claimed_at,
                1 if source == cid else (2 if source else 0),
                speaker_turn == getattr(service, "_latest_live_speaker_turn", None)
                and (speaker_turn is None or speaker_turn.startswith(session_id + ":")),
                claim, probe is not None, _unresolved_probe(service), waiting, remaining <= 0,
            )
            if decision == "ready":
                if claim:
                    gate.claimed_at = latest
                return latest
            if decision != "wait":
                return decision
            # Legacy probes may set their events outside our condition.
            legacy = probe is not None and not hasattr(probe, "probe_started_at")
            _SPEAKER_CHANGED.wait(min(remaining, 0.04) if legacy else remaining)
        return "unbound"


def start_async_speaker_probe(
    service: Any,
    pcm_b64: str,
    *,
    client_id: Any = None,
) -> None:
    """Run local ONNX speaker verification in a bounded background slot without adding wake latency."""
    raw_b64 = (pcm_b64 or "").strip()
    if not raw_b64 or getattr(service, "dry_run_apply", False):
        return
    if not _SPEAKER_PROBE_SEM.acquire(blocking=False):
        return
    inflight_ev, probe_started = begin_speaker_probe(service)

    def _probe() -> None:
        try:
            match = service._observe_speaker_pcm_if_valid(raw_b64)
            if isinstance(match, dict) and record_live_speaker_match(
                service, match, started_at=probe_started, client_id=client_id
            ):
                pct = _safe_similarity_pct(match)
                print(
                    f"Eva wake-speaker status={match.get('status')} pct={pct}",
                    flush=True,
                )
        except Exception:
            pass
        finally:
            finish_speaker_probe(service, inflight_ev)
            _SPEAKER_PROBE_SEM.release()

    try:
        threading.Thread(target=_probe, daemon=True, name="eva-wake-speaker-id").start()
    except Exception:
        finish_speaker_probe(service, inflight_ev)
        _SPEAKER_PROBE_SEM.release()


def _is_biometric_shield_active(service: Any) -> bool:
    if os.name == "nt":
        return False
    try:
        from eva.application.holostage import HoloStageManager

        mp_dir = service._model_providers_dir()
        mgr = HoloStageManager(mp_dir)
        active, _reason = mgr.biometrics.is_privacy_shield_active()
        return bool(active)
    except Exception:
        return True


def prepare_shared_voice_core_turn(
    service: Any,
    clean_text: str,
    *,
    session_id: str | None = None,
    claim: bool = False,
    speaker_turn: str | None = None,
) -> tuple[str, str, str | None]:
    """Resolve `(prompt_text, audience_mode, member_id)` for a shared live voice call.

    Fail-closed: unverified speakers, unknown voices, cross-client mismatches, and any
    manual or in-memory biometric privacy shield always stay in strict `guest` mode with
    prior-speaker context stripped.
    """
    fresh = clean_text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
    if not fresh:
        return "", "guest", None

    def guest(reason):
        if session_id:
            print(f"Eva voice-routing guest reason={reason}", flush=True)
        return fresh, "guest", None

    sample = _sample_unavailable(service, session_id, claim=claim, speaker_turn=speaker_turn)
    if isinstance(sample, str):
        return guest(sample)
    recorded = getattr(service, "_latest_live_speaker_match", None)
    from eva.operations.personal_calendar_routes import guest_state_blocks_private_view

    state = service._load_state()
    guest_shield = guest_state_blocks_private_view(state)
    if not guest_shield:
        try:
            guest_shield = is_guest_mode_active_in_mp_dir(service._model_providers_dir())
        except Exception:
            guest_shield = True
    if guest_shield:
        return guest("guest_mode")
    if _is_biometric_shield_active(service):
        return guest("privacy_shield")

    speaker_match = service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S)
    if (not isinstance(speaker_match, Mapping) or speaker_match.get("status") != "household_voice_candidate"
            or speaker_match.get("matched") is False):
        return guest("unverified" if speaker_match else "no_current_match")

    if session_id:
        with _SPEAKER_STATE_LOCK:
            bindings = getattr(service, "_voice_call_client_bindings", None)
            call_cid = str(bindings.get(session_id) or "") if isinstance(bindings, dict) else ""
        match_cid = _clean_client_id(speaker_match.get("client_id"))
        if (isinstance(bindings, dict) and not call_cid) or match_cid != call_cid:
            return guest("other_client")

    aud_mode, aud_member_id = service._resolve_living_turn_audience(
        speaker_match,
        guest_mode_active=False,
        shared_wall=True,
    )
    speaker_id = str(speaker_match.get("member_id") or "")
    with _SPEAKER_STATE_LOCK:
        gate = getattr(service, "_voice_sample_gates", {}).get(session_id)
        changed = sample is not None and (
            gate is None or sample < gate.required_since or sample != service._latest_live_speaker_started_at
            or (speaker_turn in gate.retired if speaker_turn is not None else sample < gate.untagged_since)
        )
    if changed or _unresolved_probe(service) or recorded is not getattr(service, "_latest_live_speaker_match", None):
        return guest("changed_during_lookup")
    if (aud_mode not in {"owner", "household_member"} or not speaker_id
            or (aud_mode == "owner" and speaker_id != "owner" and not speaker_id.startswith("owner-"))
            or (aud_mode == "household_member" and not aud_member_id)):
        return guest("unverified_audience")

    display_name = sanitize_speaker_display_name(speaker_match.get("display_name"))
    if display_name:
        sim_pct = _safe_similarity_pct(speaker_match)
        prompt = (
            f"[Stemherkenning: geverifieerde spreker is {display_name} ({sim_pct}% stemmatch)] "
            f"{fresh}"
        )
    else:
        prompt = fresh
    return prompt, aud_mode, aud_member_id


def run_deduped_voice_core_turn(
    service: Any,
    prompt: str,
    *,
    audience_mode: str,
    member_id: str | None = None,
    session_id: str | None = None,
    utterance: str | None = None,
    wait_seconds: float = 16.0,
    speaker_epoch: object | None = None,
    accept: Callable[[str], bool] | None = None,
) -> tuple[str | None, Any]:
    """Coalesce identical rapid/in-flight Codex voice delegations on the same session & audience."""
    sid = str(session_id or "").strip()

    def checked(result):
        if accept is not None and result[0] and not accept(result[0]):
            return None, "unconfirmed"
        return result

    if not sid:
        return checked(
            service._try_core_conversation_turn(prompt, audience_mode=audience_mode, member_id=member_id)
            if member_id
            else service._try_core_conversation_turn(prompt, audience_mode=audience_mode)
        )

    # The server's speaker confidence can fluctuate between parallel deliveries.
    norm = re.sub(r"\s+", " ", (utterance or prompt or "").strip()).casefold()
    key = (id(service), sid, audience_mode, str(member_id or ""), norm)
    now_m = time.monotonic()

    with _VOICE_DEDUP_LOCK:
        raw_inflight = getattr(service, "_voice_core_inflight", None)
        if isinstance(raw_inflight, dict):
            inflight: dict[tuple[Any, ...], tuple[threading.Event, list[tuple[str | None, Any]], object | None]] = raw_inflight
        else:
            inflight = {}
            service._voice_core_inflight = inflight
        raw_recent = getattr(service, "_voice_core_recent", None)
        if isinstance(raw_recent, dict):
            recent: dict[tuple[Any, ...], tuple[float, str | None, object | None]] = raw_recent
        else:
            recent = {}
            service._voice_core_recent = recent

        # Prune expired cache entries
        for rk in [k for k, (ts, _, _) in recent.items() if (now_m - ts) > _VOICE_DEDUP_WINDOW_S]:
            recent.pop(rk, None)

        hit = recent.get(key)
        if hit is not None and (now_m - hit[0]) <= _VOICE_DEDUP_WINDOW_S:
            if hit[2] is not speaker_epoch or hit[1] is None:
                return None, "unconfirmed"
            cached = hit[1]
        else:
            cached = None

        if cached is None:
            existing = inflight.get(key)
            if existing is not None:
                wait_ev, box, original_epoch = existing
                if original_epoch is not speaker_epoch:
                    return None, "unconfirmed"
                is_leader = False
            else:
                wait_ev = threading.Event()
                box = []
                inflight[key] = (wait_ev, box, speaker_epoch)
                is_leader = True

    if cached is not None:
        return checked((cached, None))
    if not is_leader:
        wait_ev.wait(timeout=wait_seconds)
        return checked(box[0]) if box else (None, "timeout")

    reply: str | None = None
    error: Any = "error"
    try:
        raw_res = (
            service._try_core_conversation_turn(prompt, audience_mode=audience_mode, member_id=member_id)
            if member_id
            else service._try_core_conversation_turn(prompt, audience_mode=audience_mode)
        )
        reply, error = checked(raw_res)
        return reply, error
    finally:
        with _VOICE_DEDUP_LOCK:
            box.append((reply, error))
            inflight.pop(key, None)
            if (not error and reply) or error == "unconfirmed":
                if len(recent) >= _VOICE_DEDUP_MAX_ENTRIES:
                    recent.pop(next(iter(recent)), None)
                recent[key] = (time.monotonic(), None if error else reply, speaker_epoch)
            wait_ev.set()


def local_clock_reply(service: Any, text: str, *, instant: datetime | None = None) -> str | None:
    """Standalone clock lookup, using the same recognition and clock as the live call."""
    from eva.operations.spoken_facts import public_fact_reply

    return public_fact_reply(service, None, text, instant=instant, clock_only=True)


def _private_replay(service, sid, heard):
    """Suppress duplicate handoffs without replaying a previous speaker's private result."""
    norm = re.sub(r"\s+", " ", heard.strip()).casefold()
    with _VOICE_DEDUP_LOCK:
        for index in ("_voice_core_inflight", "_voice_core_recent"):
            for key, entry in getattr(service, index, {}).items():
                if key[1] == sid and key[2] != "guest" and key[4] == norm:
                    if index == "_voice_core_inflight" or time.monotonic() - entry[0] <= _VOICE_DEDUP_WINDOW_S:
                        return True
    return False


def live_codex_reply(service, call, clean, prepare, *, timeout):
    """Keep live responses on their original lease. No retries or broadcasts."""
    from eva.operations.appliance_core_reply import PublicFact, unconfirmed_reply_message

    too_long = "Dat was te lang om in één keer door te geven. Ik heb niets verstuurd. Kun je het korter zeggen?"
    try:
        require_live_microphone(service, call)
    except RuntimeError:
        return "Deze microfoonsessie is niet actief. Open een nieuw spraakgesprek."
    if len(clean) > 1800 or len(clean.encode("utf-8")) > 4096:
        # Keep a complete request when only the optional history overflows.
        clean = clean.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
        if len(clean) > 1800 or len(clean.encode("utf-8")) > 4096:
            return too_long
    from eva.operations.spoken_facts import public_fact_reply
    answer = None if "core_turns" in getattr(call, "extensions", {}) else public_fact_reply(service, call, clean)
    if answer is not None:
        # Even public data must not be delivered to a terminated or replaced call.
        require_live_microphone(service, call)
        finish_speaker_turn(service, call.session_id)
        return answer
    if service.private_pocket_handoff is not None:
        try:
            with service.private_pocket_handoff.issue(call, clean) as ticket:
                if ticket is not None:
                    handle = service._foreground_work.begin()
                    try:
                        require_live_microphone(service, call)
                        result = service._send_pocket_voice_to_core(ticket, clean)
                        require_live_microphone(service, call)
                        return result
                    finally:
                        service._foreground_work.finish(handle)
        except (HTTPException, OSError, RuntimeError, ValueError):
            return "Ik kan niet bevestigen wat er met je privéopdracht is gebeurd."

    # Never enqueue or broadcast a late result after the SSE caller disconnects.
    if speaker_turn := getattr(call, "speaker_turn", None):
        from functools import partial
        prepare = partial(prepare, speaker_turn=speaker_turn)
    done = threading.Event()
    from eva.operations.spoken_continuation import DISCONNECTED, Superseded, deliver_once, note_guest_turn
    closed = DISCONNECTED.get()
    deadline = time.monotonic() + timeout
    from eva.operations.wall_request import destination
    target = destination.get()
    expired = "Ik kreeg niet op tijd antwoord. Ik kan niet bevestigen wat er is gelukt."
    result = expired
    def work():
        nonlocal result
        handle = service._foreground_work.begin()
        try:
            sid = call.session_id
            # Only negotiated shared calls have a server-side sample gate.
            gated = sid in getattr(service, "_voice_sample_gates", {})
            prompt, audience, member = prepare(service, clean, session_id=sid, **({"claim": True} if gated else {}))
            if audience == "guest":
                note_guest_turn(call)
                with _SPEAKER_STATE_LOCK:
                    gate = getattr(service, "_voice_sample_gates", {}).get(sid)
                    if gated and gate and (gate.saturated or speaker_turn in gate.inconclusive):
                        # Neither submit a second guest conversation nor replay a
                        # previous command. Wait for a freshly recognized reply.
                        result = ("Open een nieuw spraakgesprek." if gate.saturated
                                  else "Ik twijfel even wie er spreekt. Zeg je dat nog eens?")
                        return
            if not prompt or len(prompt.encode("utf-8")) > 4096:
                result = too_long if prompt else "Ik verstond je vraag niet. Kun je die herhalen?"
                return
            require_live_microphone(service, call)
            def verify():
                require_live_microphone(service, call)
                if _unresolved_probe(service) or prepare(service, clean, session_id=sid)[1:] != (audience, member):
                    note_guest_turn(call)
                    raise RuntimeError("Speaker changed during continuation")
                require_live_microphone(service, call)
                if closed is not None and closed.is_set():
                    raise RuntimeError("Continuation was disconnected")
            heard = clean.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
            if gated and audience == "guest" and _private_replay(service, sid, heard):
                result = Superseded()
                return
            visual = bool(getattr(call, "speaker_turn", None) and
                          getattr(call.extensions.get("core_turns"), "server_audio", False) and
                          getattr(call, "show_on_wall", False))
            surface = getattr(call.extensions.get("core_turns"), "surface", "")
            if isinstance(surface, str) and surface and (visual or re.search(
                    r"(?i)\b(?:apparaat|scherm|wandscherm|ruimte|waar ben je|waar praat|waar spreek|waar sta je|wat kun je hier)\b", heard)):
                placed = f"[Apparaat voor dit gesprek. {surface}] " + prompt
                if len(placed.encode()) <= 4096:
                    prompt = placed
            if visual:
                from eva.operations.display_speech import screen_prompt, wall_reply
                if audience == "guest":
                    result = "Ik herkende je stem bij deze vraag niet. Wil je de vraag nog eens stellen?"
                    return
                from eva.operations.wall_request import camera_view
                def check_wall():
                    verify()
                    if not target:
                        raise RuntimeError("No current display")
                    source = target()
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Display request expired")
                    return source
                if target and audience == "owner" and (view := camera_view(service, heard, check_wall)):
                    result = view
                    return
                prompt = screen_prompt(prompt, heard)
                if len(prompt.encode()) > 4096:
                    result = too_long
                    return
            refused = False

            def accept(answer):
                nonlocal refused
                if time.monotonic() >= deadline or (closed is not None and closed.is_set()):
                    return False
                try:
                    if audience != "guest" and (visual or not isinstance(answer, PublicFact)):
                        verify()
                    else:
                        require_live_microphone(service, call)
                except Exception:
                    refused = True
                    return False
                return time.monotonic() < deadline and (closed is None or not closed.is_set())

            reply, error = deliver_once(service, call, prompt, audience, member, heard, deadline,
                                        verify, run_deduped_voice_core_turn, accept=accept)
            if isinstance(reply, Superseded):
                result = reply
                return
            require_live_microphone(service, call)
            public = isinstance(reply, PublicFact) and not error and not visual
            if refused:
                result = "Ik kan het antwoord hier niet meer veilig delen. Controleer de uitkomst privé."
            else:
                result = reply if public else (
                    str(reply or "").strip() or unconfirmed_reply_message(error))
                if visual and reply and not error:
                    result = wall_reply(result)
        except Exception:
            result = "Ik kan de uitkomst niet bevestigen. Controleer eerst of het gelukt is."
        finally:
            service._foreground_work.finish(handle)
            done.set()

    threading.Thread(target=work, daemon=True, name="eva-voice-core-turn").start()
    return result if done.wait(timeout=timeout) else expired


def voice_session_snapshot(service: Any, state: Mapping[str, Any], client_id: object) -> dict[str, Any]:
    """Resolve the audience before collecting private context for a new live session."""
    client = _clean_client_id(client_id)
    recorded = getattr(service, "_latest_live_speaker_match", None)
    match = (None if not client or _unresolved_probe(service)
             else service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S))
    member = str(match.get("member_id") or "") if isinstance(match, Mapping) else ""
    if (client and isinstance(match, Mapping) and match.get("status") == "household_voice_candidate"
            and match.get("matched") is not False and _clean_client_id(match.get("client_id")) == client
            and (member == "owner" or member.startswith("owner-"))
            and not service._stage_guest({"channel": "Wandscherm", "speaker_match": match})
            and recorded is getattr(service, "_latest_live_speaker_match", None)
            and not _unresolved_probe(service)):
        return service._fast_realtime_stage_snapshot(state)
    profile = state.get("profile") or {}
    return {"household": {"guest_mode_active": True, "language": profile.get("language") or "nl-NL"}}
