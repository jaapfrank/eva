"""Collapse overlapping extensions of a long spoken turn while its answer is pending."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import threading
import time


class Superseded(str):
    """Transport marker. Never a phrase to speak."""


@dataclass(eq=False)
class _Boundary:
    pending: bool = True


@dataclass(eq=False)
class _Chain:
    submitted: str
    latest: str
    busy: bool = True
    failed: bool = True
    finished: float = 0
    boundary: _Boundary | None = None


_CHANGED = threading.Condition()
_UNBOUND = object()
DISCONNECTED = ContextVar[threading.Event | None]("spoken_request_closed", default=None)


def _extends(short: str, long: str):
    """Only split on a sentence boundary, never within a condition or negation."""
    if not long.startswith(short) or len(long) <= len(short):
        return False
    extra = long[len(short):]
    return (short[-1] in ".!?" and extra[0].isspace()
            or len(extra) > 2 and extra[0] in ".!?" and extra[1].isspace())


def note_guest_turn(call):
    """Record the boundary even when a guest request never reaches Core."""
    extensions = getattr(call, "extensions", None)
    if isinstance(extensions, dict):
        with _CHANGED:
            extensions[_UNBOUND] = _Boundary()


def deliver_once(service, call, prompt, audience, member, heard, deadline, verify, submit, *, accept=None):
    """Never debounce ordinary speech. Keep one waiting tail per active prefix.

    The first request may already have changed the world. Once it finishes,
    Core has its result in this person's conversation. Pass only new words,
    never the accepted request a second time. Reuse the full deduplication key.
    """
    # A final browser turn has already been claimed by ID. Do not retain or
    # replay its content in the legacy speculative handoff cache.
    completed = "core_turns" in getattr(call, "extensions", {})

    # Keep one opaque marker per call, without guest text or a person identifier.
    extensions = getattr(call, "extensions", None)
    if not isinstance(extensions, dict) or audience not in {"owner", "household_member"}:
        extensions = {}
    with _CHANGED:
        boundary = extensions.get(_UNBOUND)
        marked = boundary is not None and boundary.pending and heard and prompt.endswith(heard)
        if marked:
            from eva.application.direct_contact import UNBOUND_TURN, mark_unbound_turn
            prompt = mark_unbound_turn(prompt, heard)
            if len(prompt.encode("utf-8")) > 4096:
                prompt = UNBOUND_TURN + heard
                if len(prompt.encode("utf-8")) > 4096:
                    return None, "message_too_long"

    def current():
        if time.monotonic() >= deadline:
            return False
        with _CHANGED:
            return extensions.get(_UNBOUND) is boundary

    def send(text):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout"
        if not current():
            return None, "unconfirmed"
        reply, error = submit(service, text, audience_mode=audience, member_id=member,
                              session_id=None if completed else call.session_id, utterance=heard,
                              wait_seconds=remaining, **({"speaker_epoch": boundary} if boundary else {}),
                              **({"accept": accept} if accept is not None else {}))
        if not current():
            return None, "unconfirmed"
        with _CHANGED:
            if extensions.get(_UNBOUND) is not boundary:
                return None, "unconfirmed"
            if (boundary is not None and marked and not error and isinstance(reply, str)
                    and reply.strip() and not isinstance(reply, Superseded)):
                boundary.pending = False
        return reply, error

    if (completed or audience not in {"owner", "household_member"} or (audience != "owner" and not member)
            or not heard or not prompt.endswith(heard) or len(heard) < 48 or len(heard.split()) < 7):
        return send(prompt)

    key = (audience, member)
    tail = None
    with _CHANGED:
        # The lease owns the short history. Its revocation ends access for all waiters.
        active = call.extensions.setdefault(key, [])
        now = time.monotonic()
        active[:] = [c for c in active if c.busy or c.latest != c.submitted or now - c.finished <= 6]
        if any(c.submitted == heard or _extends(heard, c.submitted) for c in active):
            return Superseded(), None
        chain = next((c for c in active if _extends(c.submitted, heard)), None)
        if chain is None:
            if len(active) >= 32:
                return None, "busy"
            chain = _Chain(heard, heard, boundary=boundary)
            active.append(chain)
        else:
            if chain.boundary is not boundary:
                return None, "unconfirmed"
            if chain.latest != chain.submitted and chain.latest.startswith(heard):
                return Superseded(), None
            chain.latest = heard
            _CHANGED.notify_all()
            while chain.busy and chain.latest == heard:
                left = deadline - time.monotonic()
                if left <= 0:
                    chain.latest = chain.submitted
                    return None, "timeout"
                _CHANGED.wait(left)
            if chain.latest != heard:
                return Superseded(), None
            if chain.failed:
                chain.latest = chain.submitted
                return None, "unconfirmed"
            tail = heard[len(chain.submitted):].lstrip("!?. ").strip()
            chain.submitted = heard
            chain.busy = chain.failed = True
            prompt = prompt[:-len(heard)] + "[Vervolg op mijn vorige zin, herhaal geen eerdere actie] " + tail
    ok = False
    try:
        if tail is not None:
            verify()
            if not tail or len(prompt.encode("utf-8")) > 4096:
                return None, "invalid_extension"
        result = send(prompt)
        ok = bool(result[0] and not result[1])
        return result
    finally:
        with _CHANGED:
            chain.busy = False
            chain.failed = not ok
            chain.finished = time.monotonic()
            _CHANGED.notify_all()
