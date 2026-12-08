"""Voice-verified speaker routing for shared wall live calls (#191, #216)."""

from __future__ import annotations

from collections.abc import Mapping
import threading
import time
from typing import Any

from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir


def start_async_speaker_probe(
    service: Any,
    pcm_b64: str,
    *,
    client_id: Any = None,
) -> None:
    """Run local ONNX speaker verification in a background thread without adding wake latency."""
    raw_b64 = (pcm_b64 or "").strip()
    if not raw_b64 or getattr(service, "dry_run_apply", False):
        return
    inflight_ev = threading.Event()
    service._voice_check_inflight = inflight_ev
    probe_started = time.monotonic()

    def _probe() -> None:
        try:
            match = service._observe_speaker_pcm_if_valid(raw_b64)
            if isinstance(match, dict) and match.get("status") in {
                "household_voice_candidate",
                "unknown_voice",
            }:
                prev = getattr(service, "_latest_live_speaker_match", None)
                prev_ts = float(prev[0]) if isinstance(prev, tuple) and len(prev) == 2 else 0.0
                if prev_ts < probe_started:
                    service._latest_live_speaker_match = (time.monotonic(), dict(match))
                    if client_id:
                        service._record_active_voice_client(client_id)
                print(
                    f"Eva wake-speaker status={match.get('status')} "
                    f"name={match.get('display_name', '')} pct={match.get('similarity_pct', 0)}",
                    flush=True,
                )
        except Exception:
            pass
        finally:
            inflight_ev.set()
            if getattr(service, "_voice_check_inflight", None) is inflight_ev:
                service._voice_check_inflight = None

    threading.Thread(target=_probe, daemon=True, name="eva-wake-speaker-id").start()


def prepare_shared_voice_core_turn(
    service: Any,
    clean_text: str,
) -> tuple[str, str, str | None]:
    """Resolve `(prompt_text, audience_mode, member_id)` for a shared live voice call.

    Fail-closed: unverified speakers, unknown voices, and active privacy/guest shields
    always stay in strict `guest` mode with prior-speaker context stripped. Only an
    actively verified household voiceprint (`household_voice_candidate`) promotes the
    turn to `owner` or `household_member` without rebuilding any dashboard snapshot.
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
    if guest_shield:
        return fresh, "guest", None

    speaker_match = service._recent_live_speaker_match(max_age_s=28.0)
    if not isinstance(speaker_match, Mapping) or speaker_match.get("status") != "household_voice_candidate":
        return fresh, "guest", None

    aud_mode, aud_member_id = service._resolve_living_turn_audience(
        speaker_match,
        guest_mode_active=False,
        shared_wall=True,
    )
    if aud_mode not in {"owner", "household_member"}:
        return fresh, "guest", None

    display_name = str(speaker_match.get("display_name") or "").strip()
    if display_name:
        sim_pct = int(
            speaker_match.get("similarity_pct")
            or max(0, min(100, round(int(speaker_match.get("similarity_ppm") or 900_000) / 10_000)))
        )
        prompt = (
            f"[Stemherkenning deze spreekbeurt: de huidige spreker is {display_name} ({sim_pct}% stemmatch)] "
            f"{fresh}"
        )
    else:
        prompt = fresh
    return prompt, aud_mode, aud_member_id
