"""Voice-verified speaker routing for shared wall live calls (#191, #216)."""

from __future__ import annotations

from collections.abc import Mapping
import os
import re
import threading
import time
from typing import Any

from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir

_SPEAKER_STATE_LOCK = threading.Lock()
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
    return re.sub(r"[^a-zA-Z0-9_.-]+", "", str(raw or "").strip())[:64]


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
    if cid:
        stored["client_id"] = cid
    with _SPEAKER_STATE_LOCK:
        prev_started = float(getattr(service, "_latest_live_speaker_started_at", 0.0) or 0.0)
        if started_at < prev_started:
            return False
        service._latest_live_speaker_started_at = started_at
        service._latest_live_speaker_match = (time.monotonic(), stored)
        service._latest_live_speaker_client_id = cid
    if cid:
        service._record_active_voice_client(cid)
    return True


def clear_live_speaker_match(service: Any, *, session_id: str | None = None) -> None:
    """Clear live speaker identity on call end so the next speaker never inherits previous rights."""
    with _SPEAKER_STATE_LOCK:
        service._latest_live_speaker_started_at = time.monotonic()
        service._latest_live_speaker_match = None
        service._latest_live_speaker_client_id = ""
        if session_id:
            bindings = getattr(service, "_voice_call_client_bindings", None)
            if isinstance(bindings, dict):
                bindings.pop(session_id, None)


def bind_live_call_client(service: Any, *, session_id: str | None, client_id: Any) -> None:
    """Bind a shared live call to its client_id and drop any speaker match from another client or stale window."""
    cid = _clean_client_id(client_id)
    now_m = time.monotonic()
    with _SPEAKER_STATE_LOCK:
        if session_id and cid:
            bindings = getattr(service, "_voice_call_client_bindings", None)
            if not isinstance(bindings, dict):
                bindings = {}
                service._voice_call_client_bindings = bindings
            if len(bindings) >= _MAX_CALL_BINDINGS:
                bindings.pop(next(iter(bindings)), None)
            bindings[session_id] = cid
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
            if rec is not None or not cid:
                service._latest_live_speaker_started_at = now_m
            service._latest_live_speaker_match = None
            service._latest_live_speaker_client_id = ""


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
) -> tuple[str, str, str | None]:
    """Resolve `(prompt_text, audience_mode, member_id)` for a shared live voice call.

    Fail-closed: unverified speakers, unknown voices, cross-client mismatches, and any
    manual or in-memory biometric privacy shield always stay in strict `guest` mode with
    prior-speaker context stripped.
    """
    fresh = clean_text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()
    if not fresh:
        return "", "guest", None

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

    speaker_match = service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S)
    if not isinstance(speaker_match, Mapping) or speaker_match.get("status") != "household_voice_candidate":
        return fresh, "guest", None

    if session_id:
        with _SPEAKER_STATE_LOCK:
            bindings = getattr(service, "_voice_call_client_bindings", None)
            call_cid = str(bindings.get(session_id) or "") if isinstance(bindings, dict) else ""
        match_cid = _clean_client_id(speaker_match.get("client_id"))
        if (call_cid or match_cid) and match_cid != call_cid:
            return fresh, "guest", None

    aud_mode, aud_member_id = service._resolve_living_turn_audience(
        speaker_match,
        guest_mode_active=False,
        shared_wall=True,
    )
    if aud_mode not in {"owner", "household_member"}:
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
) -> tuple[str | None, Any]:
    """Coalesce identical rapid/in-flight Codex voice delegations on the same session & audience."""
    sid = str(session_id or "").strip()
    if not sid:
        return (
            service._try_core_conversation_turn(prompt, audience_mode=audience_mode, member_id=member_id)
            if member_id
            else service._try_core_conversation_turn(prompt, audience_mode=audience_mode)
        )

    norm = re.sub(r"\s+", " ", (prompt or "").strip()).casefold()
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
        wait_ev.wait(timeout=16.0)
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


def voice_session_snapshot(service: Any, state: Mapping[str, Any], client_id: object) -> dict[str, Any]:
    """Resolve the audience before collecting private context for a new live session."""
    match = service._recent_live_speaker_match(max_age_s=_DEFAULT_SHARED_VOICE_TTL_S)
    client = _clean_client_id(client_id)
    member = str(match.get("member_id") or "") if isinstance(match, Mapping) else ""
    if (client and isinstance(match, Mapping) and match.get("status") == "household_voice_candidate"
            and _clean_client_id(match.get("client_id")) == client
            and (member == "owner" or member.startswith("owner-"))
            and not service._stage_guest({"channel": "Wandscherm", "speaker_match": match})):
        return service._fast_realtime_stage_snapshot(state)
    profile = state.get("profile") or {}
    return {"household": {"guest_mode_active": True, "language": profile.get("language") or "nl-NL"}}
