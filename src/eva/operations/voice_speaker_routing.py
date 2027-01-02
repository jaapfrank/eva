"""Voice-verified speaker routing for shared wall live calls (#191, #216)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from http.client import HTTPException
import math
import os
import threading
import time
from typing import Any

from eva.adapters.local_tokenizer import native_text
from eva.application import task_runtime
from eva.operations.realtime_voice_codec import require_native
from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir

_SPEAKER_STATE_LOCK = threading.Lock()
_SPEAKER_CHANGED = threading.Condition(_SPEAKER_STATE_LOCK)
_FIRST_SAMPLE_GRACE_S = 0.45
_FIRST_PROBE_WAIT_S = 1.15
_SPEAKER_PROBE_SEM = threading.BoundedSemaphore(2)
_MAX_CALL_BINDINGS = 64
_DEFAULT_SHARED_VOICE_TTL_S = 35.0
_VOICE_DEDUP_LOCK = threading.Lock()


class InconclusiveVoice(str):
    """Retry without consuming the call's last public topic or renewing its lifetime."""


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
    match = task_runtime.engine().speaker_observation(rec, time.monotonic(), max_age_s)
    if match is None:
        return None
    # Never use the earlier result if another probe overtook the one we waited for.
    current = getattr(service, "_voice_check_inflight", None)
    if ((current is not None and current is not inflight) or _unresolved_probe(service)
            or rec is not getattr(service, "_latest_live_speaker_match", None)):
        return None
    return match


def sanitize_speaker_display_name(raw: Any) -> str:
    """Strip prompt-control characters and cap length for speaker names in prompts/logs."""
    text = str(raw or "")
    try:
        return require_native().speaker_display_name(text)
    except UnicodeEncodeError:
        # Escaped, unpaired surrogates are not valid name characters.
        return require_native().speaker_display_name(text.encode("utf-8", "ignore").decode())


def _clean_client_id(raw: Any) -> str:
    return native_text().voice_client_id(raw)


def _safe_similarity_pct(speaker_match: Mapping[str, Any]) -> int:
    """Extract a `[0, 100]` similarity percentage without treating `0` as falsy."""
    return native_text().voice_similarity(speaker_match if isinstance(speaker_match, dict) else dict(speaker_match))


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
            cid and sid and turn and gate is not None and gate.accepts(speaker_turn)
            and getattr(service, "_voice_call_client_bindings", {}).get(sid) == cid
        )

        # A tagged result cannot be reinterpreted as an unbound wake sample
        # after teardown, on a different device, or after its input was retired.
        if speaker_turn is not None and not bound and match.get("status") == "household_voice_candidate":
            return False
        # Only the time of a positive observation survives uncertainty.
        # Silence and household ties never renew the window or carry a name.
        now = time.monotonic()
        kind = native_text().voice_kind(match["status"], match.get("reason") == "ambiguous_household",
                                        match.get("matched") is not False and bool(match.get("member_id")))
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
            gate.publish(speaker_turn, decision, now)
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
    status, projection = native_text().voice_monitor(dict(match))
    if bound:
        print(f"Eva wall speaker check result={status}", flush=True)
    return {"ok": True, "match": projection}


def clear_live_speaker_match(service: Any, *, session_id: str | None = None) -> None:
    """Clear live speaker identity on call end so the next speaker never inherits previous rights."""
    with _SPEAKER_STATE_LOCK:
        policy = task_runtime.engine().speaker_release(
            getattr(service, "_voice_call_client_bindings", {}), session_id or "",
            getattr(service, "_latest_live_speaker_client_id", "") or "",
            getattr(service, "_latest_live_speaker_turn", "") or "", _unresolved_probe(service),
        )
        if policy == "ignore":
            return  # Paired stop and websocket teardown can race.
        if policy == "clear":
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
    with _VOICE_DEDUP_LOCK:
        native_text().voice_forget(service, session_id or None)


def live_microphone_offer(service: Any, payload: Mapping[str, Any]) -> bool:
    """Open the allow-list before negotiation. Output-only workers never enter it."""
    with _SPEAKER_STATE_LOCK:
        if not hasattr(service, "_voice_call_client_bindings"):
            service._voice_call_client_bindings = {}
    offer = payload.get("offer_sdp")
    if payload.get("for_live_call") is not True or not isinstance(offer, str):
        return False
    try:
        return require_native().microphone_offer(offer)
    except UnicodeEncodeError:
        return False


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
            # Reconnecting the same device under a new ID must not reissue
            # its earlier wake sample to the second lease.
            replacing = session_id in bindings or cid in bindings.values()
            if not replacing and len(bindings) >= _MAX_CALL_BINDINGS:
                oldest = next(iter(bindings))
                bindings.pop(oldest)
                gates.pop(oldest, None)
            bindings[session_id] = cid
            gates[session_id] = native_text().VoiceSampleGate(now_m if replacing else -1.)
            _SPEAKER_CHANGED.notify_all()
        rec = getattr(service, "_latest_live_speaker_match", None)
        last_cid = str(getattr(service, "_latest_live_speaker_client_id", "") or "")
        barrier = native_text().voice_binding_barrier(
            now_m, getattr(service, "_latest_live_speaker_started_at", 0.0),
            replacing or not cid, bool(cid and last_cid == cid),
            bool(getattr(service, "_latest_live_speaker_turn", None)),
            float(rec[0]) if isinstance(rec, tuple) and len(rec) == 2 else -1e20)
        if barrier is not None:
            service._latest_live_speaker_started_at = barrier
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
            gate.retire(session_id, input_id or "", time.monotonic())
            _SPEAKER_CHANGED.notify_all()


def _sample_unavailable(
    service: Any, session_id: str | None, *, claim: bool = False, speaker_turn=None, recheck=False,
) -> str | float | None:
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
            probe = _pending_probe(service)
            if reason := gate.before_wait(probe is not None, speaker_turn):
                return reason
            latest = getattr(service, "_latest_live_speaker_started_at", 0.0)
            source = getattr(service, "_latest_live_speaker_client_id", "")
            if probe is not None:
                gate.observe(probe, getattr(probe, "probe_started_at", math.nextafter(latest, math.inf)))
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
            if recheck:
                # A continuation must never wait for a different speaker sample.
                return "changed_during_lookup"
            # Legacy probes may set their events outside our condition.
            legacy = probe is not None and not hasattr(probe, "probe_started_at")
            _SPEAKER_CHANGED.wait(min(remaining, 0.04) if legacy else remaining)
        return "unbound"


def observe_speaker(service, audio, client_id, *, speaker_turn=None, reservation=None):
    """Use one publication gate for a wall sample and a wake-word sample."""
    event, started = reservation or begin_speaker_probe(service)
    try:
        match = (service._observe_verified_speaker_pcm(audio) if isinstance(audio, bytes)
                 else service._observe_speaker_pcm_if_valid(audio))
        accepted = isinstance(match, dict) and record_live_speaker_match(
            service, match, started_at=started, client_id=client_id, speaker_turn=speaker_turn,
        )
        return match, accepted
    finally:
        finish_speaker_probe(service, event)


def start_async_speaker_probe(
    service: Any,
    pcm_b64: str | bytes,
    *,
    client_id: Any = None,
) -> None:
    """Run local ONNX speaker verification in a bounded background slot without adding wake latency."""
    audio = pcm_b64 if isinstance(pcm_b64, bytes) else (pcm_b64 or "").strip()
    if not audio or getattr(service, "dry_run_apply", False):
        return
    if not _SPEAKER_PROBE_SEM.acquire(blocking=False):
        return
    # Reserve before scheduling so a slower thread cannot claim a later turn.
    reservation = begin_speaker_probe(service)

    def _probe() -> None:
        try:
            match, accepted = observe_speaker(service, audio, client_id, reservation=reservation)
            if accepted:
                print(f"Eva wake-speaker status={match.get('status')} pct={_safe_similarity_pct(match)}", flush=True)
        except Exception:
            pass
        finally:
            _SPEAKER_PROBE_SEM.release()

    try:
        threading.Thread(target=_probe, daemon=True, name="eva-wake-speaker-id").start()
    except Exception:
        finish_speaker_probe(service, reservation[0])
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


def _speaker_access(service, match, *, session: str = "", preview: str | None = None):
    evidence = dict(match) if isinstance(match, Mapping) else {}
    observed = _clean_client_id(evidence.get("client_id"))
    with _SPEAKER_STATE_LOCK:
        return task_runtime.engine().speaker_access(
            evidence, observed, getattr(service, "_voice_call_client_bindings", None), session, preview,
        )


def _speaker_route(service, session_id, speaker_turn, *, claim=False, recheck=False):
    """Resolve the current participant without rebuilding the spoken prompt."""
    def guest(reason):
        if session_id:
            print(f"Eva voice-routing guest reason={reason}", flush=True)
        return None, "", "guest", None

    sample = _sample_unavailable(service, session_id, claim=claim, speaker_turn=speaker_turn, recheck=recheck)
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

    if recheck:
        # A fresh wait would attach a new probe to an already admitted turn.
        speaker_match = task_runtime.engine().speaker_observation(
            recorded, time.monotonic(), _DEFAULT_SHARED_VOICE_TTL_S,
        )
    else:
        speaker_match = service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S)
    reason, speaker_id = _speaker_access(service, speaker_match, session=session_id or "")
    if reason:
        return guest(reason)

    aud_mode, aud_member_id = service._resolve_living_turn_audience(
        speaker_match,
        guest_mode_active=False,
        shared_wall=True,
    )
    with _SPEAKER_STATE_LOCK:
        gate = getattr(service, "_voice_sample_gates", {}).get(session_id)
        changed = sample is not None and (
            gate is None or not gate.current(sample, speaker_turn) or sample != service._latest_live_speaker_started_at
        )
    if changed or _unresolved_probe(service) or recorded is not getattr(service, "_latest_live_speaker_match", None):
        return guest("changed_during_lookup")
    return speaker_match, speaker_id, aud_mode, aud_member_id


def guest_observation(service, session_id, speaker_turn, *, claim=False):
    """Only a live, unknown voice can claim a local visitor reading."""
    record = getattr(service, "_latest_live_speaker_match", None)
    sample = _sample_unavailable(service, session_id, speaker_turn=speaker_turn, recheck=True, claim=claim)
    if not isinstance(sample, float):
        return None
    observation = task_runtime.engine().speaker_observation(record, time.monotonic(), _DEFAULT_SHARED_VOICE_TTL_S)
    if (observation and observation.get("status") == "unknown_voice"
            and record is getattr(service, "_latest_live_speaker_match", None)):
        return record
    return None


def same_speaker(service, session_id, speaker_turn, speaker, audience, member, *, claim=False):
    """Recheck the admitted voice without waiting for another sample or rebuilding the prompt."""
    if not speaker or _unresolved_probe(service):
        return False
    _, current, mode, participant = _speaker_route(service, session_id, speaker_turn, claim=claim, recheck=True)
    return ((current, mode, participant) == (speaker, audience, member)
            and native_text().voice_audience_valid(current, mode or "", bool(participant)))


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
    fresh, _ = task_runtime.engine().speaker_text(clean_text)
    prompt, audience, member, _ = _prepare_speaker_turn(service, fresh, session_id, speaker_turn, claim)
    return prompt, audience, member


def _prepare_speaker_turn(service, fresh, session_id, speaker_turn, claim):
    """Keep the original speaker ID for rechecks without exposing it in the prompt."""
    if not fresh:
        return "", "guest", None, None

    speaker_match, speaker_id, aud_mode, aud_member_id = _speaker_route(
        service, session_id, speaker_turn, claim=claim,
    )
    if speaker_match is None:
        return fresh, "guest", None, None
    prompt = native_text().voice_prompt(
        fresh, speaker_id, aud_mode or "", bool(aud_member_id),
        sanitize_speaker_display_name(speaker_match.get("display_name")), _safe_similarity_pct(speaker_match),
    )
    if prompt is None:
        if session_id:
            print("Eva voice-routing guest reason=unverified_audience", flush=True)
        return fresh, "guest", None, None
    return prompt, aud_mode, aud_member_id, speaker_id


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

    def send():
        return checked(
            service._try_core_conversation_turn(prompt, audience_mode=audience_mode, member_id=member_id)
            if member_id
            else service._try_core_conversation_turn(prompt, audience_mode=audience_mode)
        )

    if not sid:
        return send()

    native = native_text()
    with _VOICE_DEDUP_LOCK:
        claim = native.voice_claim(service, sid, audience_mode, str(member_id or ""),
                                   (utterance or prompt or "").casefold(), speaker_epoch,
                                   time.monotonic(), threading.Event)
    if not claim:
        return None, "unconfirmed"
    if "cached" in claim:
        return checked((claim["cached"], None))
    if "key" not in claim:
        claim["event"].wait(timeout=wait_seconds)
        return checked(claim["box"][0]) if claim["box"] else (None, "timeout")

    reply, error = None, "error"
    try:
        reply, error = send()
        return reply, error
    finally:
        try:
            with _VOICE_DEDUP_LOCK:
                native.voice_complete(service, claim["key"], reply, error, time.monotonic())
        finally:
            claim["event"].set()


def local_clock_reply(service: Any, text: str, *, instant: datetime | None = None) -> str | None:
    """Standalone clock lookup, using the same recognition and clock as the live call."""
    from eva.operations.spoken_facts import public_fact_reply

    return public_fact_reply(service, None, text, instant=instant, clock_only=True)


def _private_replay(service, sid, heard):
    """Suppress duplicate handoffs without replaying a previous speaker's private result."""
    with _VOICE_DEDUP_LOCK:
        return native_text().voice_private_replay(service, sid, heard.casefold(), time.monotonic())


def live_codex_reply(service, call, clean, prepare, *, timeout):
    """Keep live responses on their original lease. No retries or broadcasts."""
    from eva.operations.appliance_core_reply import PrivateTask, PublicFact, RoomReading, unconfirmed_reply_message

    too_long = "Dat was te lang om in één keer door te geven. Ik heb niets verstuurd. Kun je het korter zeggen?"
    try:
        require_live_microphone(service, call)
    except RuntimeError:
        return "Deze microfoonsessie is niet actief. Open een nieuw spraakgesprek."
    heard, clean = task_runtime.engine().speaker_text(clean)
    if clean is None:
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
    shared_route = prepare is prepare_shared_voice_core_turn
    speaker_turn = getattr(call, "speaker_turn", None)
    if speaker_turn and not shared_route:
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

    def current():
        return time.monotonic() < deadline and (closed is None or not closed.is_set())

    def work():
        nonlocal result
        handle = service._foreground_work.begin()
        try:
            sid = call.session_id
            # Only negotiated shared calls have a server-side sample gate.
            gated = sid in getattr(service, "_voice_sample_gates", {})
            if shared_route:
                prompt, audience, member, bound_speaker = _prepare_speaker_turn(service, heard, sid, speaker_turn, gated)
            else:
                bound_speaker = None
                prompt, audience, member = prepare(service, clean, session_id=sid, **({"claim": True} if gated else {}))
            # A closed SSE request cannot start an action after a slow speaker probe.
            if not current():
                return
            if audience == "guest":
                note_guest_turn(call)
                with _SPEAKER_STATE_LOCK:
                    gate = getattr(service, "_voice_sample_gates", {}).get(sid)
                    if gated and gate and gate.rejected(speaker_turn):
                        # Neither submit a second guest conversation nor replay a
                        # previous command. Wait for a freshly recognized reply.
                        result = ("Open een nieuw spraakgesprek." if gate.saturated
                                  else InconclusiveVoice("Ik twijfel even wie er spreekt. Zeg je dat nog eens?"))
                        return
            if not prompt or len(prompt.encode("utf-8")) > 4096:
                result = too_long if prompt else "Ik verstond je vraag niet. Kun je die herhalen?"
                return

            def verify():
                require_live_microphone(service, call)
                if not current():
                    raise RuntimeError("Continuation was disconnected")
                if shared_route:
                    valid = same_speaker(service, sid, speaker_turn, bound_speaker, audience, member)
                else:
                    valid = not _unresolved_probe(service) and prepare(service, clean, session_id=sid)[1:] == (audience, member)
                if not valid:
                    note_guest_turn(call)
                    raise RuntimeError("Speaker changed during continuation")
                require_live_microphone(service, call)
                if not current():
                    raise RuntimeError("Continuation was disconnected")

            require_live_microphone(service, call)
            if gated and audience == "guest" and _private_replay(service, sid, heard):
                result = Superseded()
                return
            turns = call.extensions.get("core_turns")
            on_device = bool(speaker_turn and getattr(turns, "server_audio", False))
            visual = bool(on_device and getattr(call, "show_on_wall", False))
            surface = getattr(turns, "surface", "")
            if isinstance(surface, str) and surface:
                prompt = native_text().voice_surface_prompt(prompt, heard, surface, visual)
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
                    if not current():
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
                if not current():
                    return False
                try:
                    if audience != "guest" and (visual or not isinstance(answer, PublicFact)):
                        verify()
                    else:
                        require_live_microphone(service, call)
                except Exception:
                    refused = True
                    return False
                return current()

            reply = None
            room_subject = None
            room_parent = None
            task_parent = None
            named_task = False
            delivery_words = heard
            if gated and audience == "owner" and on_device and not visual:
                verify()
                room = task = None
                if getattr(turns, "server_pcm", False):
                    # Atomically consume the prior playback proof for this input.
                    with turns.lock:
                        if speaker_turn != f"{sid}:{turns.current}":
                            result = Superseded()
                            return
                        room, task = getattr(turns, "room_ref", None), getattr(turns, "task_ref", None)
                        turns.room_ref = turns.task_ref = None
                route, room_subject, explicit = native_text().voice_private_route(
                    heard, prompt, bound_speaker or "", room, task, time.monotonic(),
                )
                if route == "unbound" or (route == "task" and task is None):
                    note_guest_turn(call)
                elif route == "task" and task is not None and task.token:
                    from eva.operations.voice_core_session import read_spoken_task
                    reply, _ = read_spoken_task(service, prompt, task_ref=task.token)
                    if not accept(reply):
                        result = Superseded()
                        return
                elif route == "task":
                    # Core will re-read the status from the committed pair.
                    task_parent = task
                elif route == "core" and getattr(turns, "task_playback_proof", False):
                    named_task = bool(native_text().named_task_topic(heard))
                    if not named_task:
                        # The bound utterance is a follow-up, but no matching
                        # playback survived. Do not recover it from the journal.
                        note_guest_turn(call)
                elif explicit:
                    prompt = prompt[:-len(heard)] + explicit
                    delivery_words = explicit
                    room_parent = room
                elif route == "home":
                    try:
                        reply = service._fastpath.verified_home_read(heard)
                    except (OSError, ValueError, RuntimeError):
                        reply = None
                    if reply:
                        # A local measurement also interrupts the journal's
                        # sequence of private task questions.
                        note_guest_turn(call)
                        if not accept(reply):
                            result = Superseded()
                            return
            if not reply:
                reply, error = deliver_once(service, call, prompt, audience, member, delivery_words, deadline,
                                            verify, run_deduped_voice_core_turn, accept=accept)
            else:
                error = None
            if isinstance(reply, Superseded):
                result = reply
                return
            require_live_microphone(service, call)
            public = isinstance(reply, PublicFact) and not error and not visual
            if refused:
                result = "Ik kan het antwoord hier niet meer veilig delen. Controleer de uitkomst privé."
            else:
                result = reply if public or isinstance(reply, PrivateTask) and not error and audience == "owner" else (
                    str(reply or "").strip() or unconfirmed_reply_message(error))
                if visual and reply and not error:
                    result = wall_reply(result)
                elif audience == "guest" and not public and not error and getattr(call, "speaker_turn", None):
                    from eva.operations.display_speech import GuestReply
                    result = GuestReply(result)
                if (not public and not error and reply and gated and audience in {"owner", "household_member"}
                        and speaker_turn and getattr(turns, "server_pcm", False)):
                    # Reuse belongs to the verified participant, never a browser hint.
                    with turns.lock:
                        if speaker_turn != f"{sid}:{turns.current}":
                            result = Superseded()
                            return
                        if bound_speaker:
                            turns.reader_identity = (audience, str(member or ""), bound_speaker)
                        if bound_speaker and isinstance(reply, PrivateTask) and (named_task or task_parent):
                            from eva.operations.voice_core_session import _TaskReference
                            turns.task_ref = _TaskReference(
                                None, bound_speaker, turns.current,
                                task_parent.until if task_parent else time.monotonic() + 300,
                            )
                        if room_subject and bound_speaker and isinstance(reply, RoomReading):
                            from eva.operations.voice_core_session import _RoomReference
                            turns.room_ref = _RoomReference(
                                room_subject, bound_speaker, turns.current,
                                room_parent.until if room_parent else time.monotonic() + 300,
                                room_parent.depth + 1 if room_parent else 1,
                            )
        except Exception:
            result = "Ik kan de uitkomst niet bevestigen. Controleer eerst of het gelukt is."
        finally:
            service._foreground_work.finish(handle)
            done.set()

    threading.Thread(target=work, daemon=True, name="eva-voice-core-turn").start()
    return result if done.wait(timeout=timeout) else expired


def voice_session_snapshot(service: Any, state: Mapping[str, Any], client_id: object) -> dict[str, Any]:
    """Resolve the audience before collecting private context for a new live session."""
    # A new microphone is intentionally unbound. Do not look up the last
    # person or acquire the speaker lock while negotiating that connection.
    if client_id and (client := _clean_client_id(client_id)) and not _unresolved_probe(service):
        recorded = getattr(service, "_latest_live_speaker_match", None)
        match = service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S)
        reason, _ = _speaker_access(service, match, preview=client)
        if (not reason
                and not service._stage_guest({"channel": "Wandscherm", "speaker_match": match})
                and recorded is getattr(service, "_latest_live_speaker_match", None)
                and not _unresolved_probe(service)):
            return service._fast_realtime_stage_snapshot(state)
    profile = state.get("profile") or {}
    return {"household": {"guest_mode_active": True, "language": profile.get("language") or "nl-NL"}}
