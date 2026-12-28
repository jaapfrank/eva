"""One transition of the shared microphone gate. No identity or content crosses the ABI."""

from math import isfinite

from eva.operations.native_rust_bridge import get_native_rust_lib

_OUTCOMES = ("wait", "ready", "other_client", "probe_no_result", "probe_timeout",
             "sample_expired", "different_turn", "sample_already_used", "no_sample")


def sample_decision(latest: float, required: float, claimed: float, source: int,
                    same_turn: bool, consume: bool, pending: bool, unresolved: bool,
                    observed: bool, expired: bool) -> str:
    decide = getattr(get_native_rust_lib(), "eva_voice_gate_v1", None)
    if decide is not None:
        code = decide(latest, required, claimed, source, same_turn, consume, pending, unresolved, observed, expired)
        return _OUTCOMES[code] if 0 <= code < len(_OUTCOMES) else "probe_no_result"
    # Compatibility with existing installations without the Rust library.
    if not all(map(isfinite, (latest, required, claimed))) or source not in (0, 1, 2):
        return "probe_no_result"
    if not pending:
        if source == 1 and latest >= required and not unresolved and same_turn:
            if not consume or latest > claimed:
                return "ready"
        elif observed:
            return "other_client" if source == 2 else "probe_no_result"
    if not expired:
        return "wait"
    if pending or observed:
        return "probe_timeout"
    if unresolved:
        return "probe_no_result"
    if latest < required:
        return "sample_expired"
    if not same_turn:
        return "different_turn"
    if consume and source == 1 and latest <= claimed:
        return "sample_already_used"
    return "other_client" if source == 2 else "no_sample"

_PUBLICATION = ("ignore", "cancel", "publish", "confirm", "hold", "quiet")


def publication(started: float, latest: float, probe: float, now: float, confirmed: float, ttl: float,
                kind: int, bound: bool, continuing: bool, same_input: bool) -> str:
    """Order observations and distinguish household ties from an actual unknown."""
    decide = getattr(get_native_rust_lib(), "eva_voice_publication_v1", None)
    if decide is not None:
        code = decide(started, latest, probe, now, confirmed, ttl, kind, bound, continuing, same_input)
        return _PUBLICATION[code] if 0 <= code < len(_PUBLICATION) else "ignore"
    if (not all(map(isfinite, (started, latest, probe, now, confirmed, ttl))) or kind not in range(4)
            or (kind == 3 and not bound)):
        return "ignore"
    recent = bound and continuing and confirmed >= 0 and 0 <= now - confirmed <= ttl
    if started < max(latest, probe):
        return "cancel" if not same_input and (kind == 3 or (kind == 2 and recent)) else "ignore"
    if kind == 1 and bound:
        return "confirm"
    if kind in (2, 3) and recent:
        return "hold"
    return "quiet" if kind == 3 else "publish"
