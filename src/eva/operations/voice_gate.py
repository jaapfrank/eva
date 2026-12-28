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
