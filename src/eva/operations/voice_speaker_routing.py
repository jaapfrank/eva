"""Voice-verified speaker routing for shared wall live calls (#191, #216)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import base64
import os
import re
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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


def record_live_speaker_match(
    service: Any,
    match: Mapping[str, Any],
    *,
    started_at: float,
    client_id: Any = None,
) -> bool:
    """Thread-safe, start-time-ordered speaker match update (prevents older probes clobbering newer)."""
    if match.get("status") not in {"household_voice_candidate", "unknown_voice"}:
        return False
    cid = _clean_client_id(client_id)
    stored = dict(match)
    stored.pop("client_id", None)
    if cid:
        stored["client_id"] = cid
    with _SPEAKER_STATE_LOCK:
        prev_started = float(getattr(service, "_latest_live_speaker_started_at", 0.0) or 0.0)
        if started_at < prev_started:
            return False
        service._latest_live_speaker_started_at = started_at
        service._latest_live_speaker_match = (time.monotonic(), stored)
        service._latest_live_speaker_client_id = cid
        _SPEAKER_CHANGED.notify_all()
    if cid:
        service._record_active_voice_client(cid)
    return True


def clear_live_speaker_match(service: Any, *, session_id: str | None = None) -> None:
    """Clear live speaker identity on call end so the next speaker never inherits previous rights."""
    with _SPEAKER_STATE_LOCK:
        service._latest_live_speaker_started_at = time.monotonic()
        service._latest_live_speaker_match = None
        service._latest_live_speaker_client_id = ""
        for table in ("_voice_call_client_bindings", "_voice_first_turns"):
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
    now_m = time.monotonic()
    with _SPEAKER_STATE_LOCK:
        if session_id:
            bindings = getattr(service, "_voice_call_client_bindings", None)
            if not isinstance(bindings, dict):
                bindings = service._voice_call_client_bindings = {}
            first = getattr(service, "_voice_first_turns", None)
            if not isinstance(first, dict):
                first = service._voice_first_turns = {}
            if len(bindings) >= _MAX_CALL_BINDINGS:
                oldest = next(iter(bindings))
                bindings.pop(oldest)
                first.pop(oldest, None)
            bindings[session_id] = cid
            if cid:
                first[session_id] = None
            _SPEAKER_CHANGED.notify_all()
        rec = getattr(service, "_latest_live_speaker_match", None)
        last_cid = str(getattr(service, "_latest_live_speaker_client_id", "") or "")
        keep_wake_handoff = (
            isinstance(rec, tuple)
            and len(rec) == 2
            and bool(cid)
            and last_cid == cid
            and (now_m - float(rec[0])) <= _WAKE_HANDOFF_TTL_S
        )
        if not keep_wake_handoff:
            # A same-device probe may already be running. Preserve the last
            # result/stop barrier; never reinstate a pre-stop or stale check.
            service._latest_live_speaker_started_at = max(
                getattr(service, "_latest_live_speaker_started_at", 0.0),
                now_m - _WAKE_HANDOFF_TTL_S if cid else now_m)
            service._latest_live_speaker_match = None
            service._latest_live_speaker_client_id = ""


def _wait_for_first_sample(service: Any, session_id: str | None) -> bool:
    """Share one bounded wait for the first same-client sample across concurrent turns."""
    with _SPEAKER_CHANGED:
        first = getattr(service, "_voice_first_turns", {})
        bindings = getattr(service, "_voice_call_client_bindings", {})
        if not session_id or session_id not in first:
            return True
        cid = bindings.get(session_id)
        if first[session_id] is None:
            first[session_id] = time.monotonic()
        started = first[session_id]
        try:
            while cid and bindings.get(session_id) == cid:
                inflight = getattr(service, "_voice_check_inflight", None)
                checking = isinstance(inflight, threading.Event) and not inflight.is_set()
                if not checking and getattr(service, "_latest_live_speaker_client_id", "") == cid:
                    return True
                limit = _FIRST_PROBE_WAIT_S if checking else _FIRST_SAMPLE_GRACE_S
                remaining = started + limit - time.monotonic()
                if remaining <= 0:
                    return False
                # Synchronous probes complete outside this condition, so also
                # wake briefly while a check is active.
                _SPEAKER_CHANGED.wait(min(remaining, 0.04) if checking else remaining)
            return False
        finally:
            first.pop(session_id, None)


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
    inflight_ev = threading.Event()
    probe_started = time.monotonic()

    def _probe() -> None:
        try:
            match = service._observe_speaker_pcm_if_valid(raw_b64)
            if isinstance(match, dict) and record_live_speaker_match(
                service, match, started_at=probe_started, client_id=client_id
            ):
                safe_name = sanitize_speaker_display_name(match.get("display_name"))
                pct = _safe_similarity_pct(match)
                print(
                    f"Eva wake-speaker status={match.get('status')} name={safe_name} pct={pct}",
                    flush=True,
                )
        except Exception:
            pass
        finally:
            inflight_ev.set()
            with _SPEAKER_STATE_LOCK:
                if getattr(service, "_voice_check_inflight", None) is inflight_ev:
                    service._voice_check_inflight = None
                _SPEAKER_CHANGED.notify_all()
            _SPEAKER_PROBE_SEM.release()

    with _SPEAKER_STATE_LOCK:
        service._voice_check_inflight = inflight_ev
    try:
        threading.Thread(target=_probe, daemon=True, name="eva-wake-speaker-id").start()
    except Exception:
        inflight_ev.set()
        with _SPEAKER_STATE_LOCK:
            if getattr(service, "_voice_check_inflight", None) is inflight_ev:
                service._voice_check_inflight = None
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
    clip_match: Mapping[str, Any] | None = None,
) -> tuple[str, str, str | None]:
    """Resolve `(prompt_text, audience_mode, member_id)` for a shared live voice call.

    Fail-closed: unverified speakers, unknown voices, cross-client mismatches, and any
    manual or in-memory biometric privacy shield always stay in strict `guest` mode with
    prior-speaker context stripped.
    """
    fresh = clean_text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
    if not fresh:
        return "", "guest", None

    if not _wait_for_first_sample(service, session_id):
        return fresh, "guest", None
    state = service._load_state()
    if not isinstance(state, Mapping):
        return fresh, "guest", None
    living = state.get("living")
    if living is not None and not isinstance(living, Mapping):
        return fresh, "guest", None
    guest_shield = bool(
        state.get("guest_mode_active", False)
        or (living and (living.get("guest_mode", False) or living.get("guest_mode_active", False)))
    )
    if not guest_shield:
        try:
            guest_shield = is_guest_mode_active_in_mp_dir(service._model_providers_dir())
        except Exception:
            guest_shield = True
    if not guest_shield:
        guest_shield = _is_biometric_shield_active(service)
    if guest_shield:
        return fresh, "guest", None

    # A standalone display turn uses only evidence from that exact utterance.
    speaker_match = (clip_match if clip_match is not None else
                     service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S))
    if (not isinstance(speaker_match, Mapping) or speaker_match.get("status") != "household_voice_candidate"
            or speaker_match.get("matched") is False):
        return fresh, "guest", None

    if session_id:
        with _SPEAKER_STATE_LOCK:
            bindings = getattr(service, "_voice_call_client_bindings", None)
            call_cid = str(bindings.get(session_id) or "") if isinstance(bindings, dict) else ""
        match_cid = _clean_client_id(speaker_match.get("client_id"))
        if (isinstance(bindings, dict) and not call_cid) or match_cid != call_cid:
            return fresh, "guest", None

    recorded = getattr(service, "_latest_live_speaker_match", None)
    aud_mode, aud_member_id = service._resolve_living_turn_audience(
        speaker_match,
        guest_mode_active=False,
        shared_wall=True,
    )
    speaker_id = str(speaker_match.get("member_id") or "")
    pending = getattr(service, "_voice_check_inflight", None)
    if ((clip_match is None and (
            (isinstance(pending, threading.Event) and not pending.is_set())
            or recorded is not getattr(service, "_latest_live_speaker_match", None)))
            or aud_mode not in {"owner", "household_member"} or not speaker_id
            or (aud_mode == "owner" and speaker_id != "owner" and not speaker_id.startswith("owner-"))
            or (aud_mode == "household_member" and not aud_member_id)):
        return fresh, "guest", None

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
) -> tuple[str | None, Any]:
    """Coalesce identical rapid/in-flight Codex voice delegations on the same session & audience."""
    sid = str(session_id or "").strip()
    if not sid:
        return (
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
            inflight: dict[tuple[Any, ...], tuple[threading.Event, list[tuple[str | None, Any]]]] = raw_inflight
        else:
            inflight = {}
            service._voice_core_inflight = inflight
        raw_recent = getattr(service, "_voice_core_recent", None)
        if isinstance(raw_recent, dict):
            recent: dict[tuple[Any, ...], tuple[float, str]] = raw_recent
        else:
            recent = {}
            service._voice_core_recent = recent

        # Prune expired cache entries
        for rk in [k for k, (ts, _) in recent.items() if (now_m - ts) > _VOICE_DEDUP_WINDOW_S]:
            recent.pop(rk, None)

        hit = recent.get(key)
        if hit is not None and (now_m - hit[0]) <= _VOICE_DEDUP_WINDOW_S:
            return hit[1], None

        existing = inflight.get(key)
        if existing is not None:
            wait_ev, box = existing
            is_leader = False
        else:
            wait_ev = threading.Event()
            box = []
            inflight[key] = (wait_ev, box)
            is_leader = True

    if not is_leader:
        wait_ev.wait(timeout=wait_seconds)
        return box[0] if box else (None, "timeout")

    reply: str | None = None
    error: Any = "error"
    try:
        raw_res = (
            service._try_core_conversation_turn(prompt, audience_mode=audience_mode, member_id=member_id)
            if member_id
            else service._try_core_conversation_turn(prompt, audience_mode=audience_mode)
        )
        reply, error = raw_res
        return reply, error
    finally:
        with _VOICE_DEDUP_LOCK:
            box.append((reply, error))
            inflight.pop(key, None)
            if not error and reply:
                if len(recent) >= _VOICE_DEDUP_MAX_ENTRIES:
                    recent.pop(next(iter(recent)), None)
                recent[key] = (time.monotonic(), reply)
            wait_ev.set()


_CLOCK_REQUEST = re.compile(
    r"(?:(?:hé |hey |hoi )?eva[ ,]+)?(?:(?:en|maar|nou) )?"
    r"(?:(?:kun|kan|wil) je (?:me |mij )?(?:even )?(?:vertellen |zeggen )?)?"
    r"(?:hoe ?laat (?:is het|is 't|het is)|wat is (?:nu )?de (?:huidige |lokale |actuele )?tijd"
    r"|welke tijd is het|geef (?:me )?de (?:huidige |lokale |actuele )?tijd)"
    r"(?: (?:nu|nou|precies|hier|op dit moment|dan|al|eigenlijk)){0,3}[?.! ]*",
    re.IGNORECASE,
)


def local_clock_reply(service: Any, text: str, *, instant: datetime | None = None) -> str | None:
    """Answer only a standalone local clock question. A date, other zone or action stays with Core."""
    fresh = text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
    if not _CLOCK_REQUEST.fullmatch(" ".join(fresh.split())):
        return None
    try:
        profile = service._load_state().get("profile") or {}
        zone = ZoneInfo(profile.get("time_zone") or "Europe/Amsterdam")
    except (OSError, ValueError, ZoneInfoNotFoundError, TypeError, AttributeError):
        return None
    local = datetime.now(zone) if instant is None else instant.astimezone(zone)
    return f"Het is nu {local:%H:%M}."


def live_codex_reply(service, call, clean, prepare, *, timeout):
    """Keep live responses on their original lease. No retries or broadcasts."""
    from eva.operations.appliance_core_reply import unconfirmed_reply_message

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
    clock_reply = local_clock_reply(service, clean)
    if clock_reply is not None:
        return clock_reply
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
        except (OSError, RuntimeError, ValueError):
            return "Ik kan niet bevestigen wat er met je privéopdracht is gebeurd."

    # The outer SSE transport sends keepalives while Core is working. Its
    # caller may disconnect, so never enqueue or broadcast a late result.
    done = threading.Event()
    deadline = time.monotonic() + timeout
    expired = "Ik kreeg niet op tijd antwoord. Ik kan niet bevestigen wat er is gelukt."
    result = expired

    def work():
        nonlocal result
        handle = service._foreground_work.begin()
        try:
            sid = call.session_id
            prompt, audience, member = prepare(service, clean, session_id=sid)
            if not prompt or len(prompt.encode("utf-8")) > 4096:
                result = too_long if prompt else "Ik verstond je vraag niet. Kun je die herhalen?"
                return
            require_live_microphone(service, call)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            reply, error = run_deduped_voice_core_turn(service, prompt,
                audience_mode=audience, member_id=member, session_id=sid,
                utterance=clean.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0],
                wait_seconds=remaining)
            require_live_microphone(service, call)
            if audience != "guest" and prepare(service, clean, session_id=sid)[1:] != (audience, member):
                result = "Ik kan het antwoord hier niet meer veilig delen. Controleer de uitkomst privé."
            else:
                result = str(reply or "").strip() or unconfirmed_reply_message(error)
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
    pending = getattr(service, "_voice_check_inflight", None)
    match = (None if not client or isinstance(pending, threading.Event) and not pending.is_set()
             else service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S))
    member = str(match.get("member_id") or "") if isinstance(match, Mapping) else ""
    if (client and isinstance(match, Mapping) and match.get("status") == "household_voice_candidate"
            and match.get("matched") is not False and _clean_client_id(match.get("client_id")) == client
            and (member == "owner" or member.startswith("owner-"))
            and not service._stage_guest({"channel": "Wandscherm", "speaker_match": match})):
        return service._fast_realtime_stage_snapshot(state)
    profile = state.get("profile") or {}
    return {"household": {"guest_mode_active": True, "language": profile.get("language") or "nl-NL"}}


def wall_pcm_turn(service: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
    """One bounded display utterance, no peer connection or client-provided speaker/text."""
    from eva.operations.appliance_fastpath import _WAKE_RE, _wake_prompt_echo
    from eva.operations.appliance_core_reply import unconfirmed_reply_message

    pcm = payload.get("audio_pcm_b64")
    client = _clean_client_id(payload.get("client_id"))
    empty = {"ok": False, "reason": "empty"}
    if not client or not isinstance(pcm, str) or len(pcm) > 426668:
        return empty
    try:
        size = len(base64.b64decode(pcm, validate=True))
    except ValueError:
        return empty
    if not 6400 <= size <= 320000 or size % 2:
        return empty
    start = time.monotonic()
    result = service._wake_daemon.transcribe_pcm16_b64(pcm, wake_context=payload.get("opening") is True)
    clean = str(result.get("transcript") or "").strip() if result.get("ok") else ""
    if match := _WAKE_RE.match(clean):
        clean = match.group(1).strip()
    if (len(clean) > 1800 or not re.search(r"\w", clean) or _wake_prompt_echo(clean)
            or re.fullmatch(r"(?:h[eé]+y?[\s,]+)?eva[\s,!.?]*", clean, re.I)):
        print("Eva wall-pcm empty", flush=True)
        return empty
    if re.fullmatch(r"(?:stop|klaar|tot zo|bedankt|dank je(?: wel)?)(?: eva)?[.! ]*", clean, re.I):
        return {"ok": True, "end": True}

    reply = local_clock_reply(service, clean)
    kind = "clock" if reply else "core"
    if not reply:
        # Never inherit the previous speaker's permissions when this sample fails.
        observed = service._observe_speaker_pcm_if_valid(pcm) or {}
        prompt, audience, member = prepare_shared_voice_core_turn(service, clean, clip_match=observed)
        if not prompt or len(prompt.encode("utf-8")) > 4096:
            return empty
        handle = service._foreground_work.begin()
        try:
            answer, error = run_deduped_voice_core_turn(
                service, prompt, audience_mode=audience, member_id=member,
                session_id="wall-pcm:" + client, utterance=clean,
            )
        finally:
            service._foreground_work.finish(handle)
        if audience != "guest" and prepare_shared_voice_core_turn(
            service, clean, clip_match=observed
        )[1:] != (audience, member):
            return {"ok": True, "reply_text": "Controleer het antwoord privé."}
        reply = str(answer or "").strip() or unconfirmed_reply_message(error)
    print(f"Eva wall-pcm {kind} elapsed_ms={round((time.monotonic() - start) * 1000)}", flush=True)
    return {"ok": True, "reply_text": reply}
