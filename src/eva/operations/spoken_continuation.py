"""Collapse overlapping extensions of a long spoken turn while its answer is pending."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import threading
import time


class Superseded(str):
    """Transport marker. Never a phrase to speak."""


@dataclass(eq=False)
class _Chain:
    submitted: str
    latest: str
    busy: bool = True
    failed: bool = True
    finished: float = 0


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
            extensions[_UNBOUND] = True


def deliver_once(service, call, prompt, audience, member, heard, deadline, verify, submit):
    """Never debounce ordinary speech. Keep one waiting tail per active prefix.

    The first request may already have changed the world. Once it finishes,
    Core has its result in this person's conversation. Pass only new words,
    never the accepted request a second time. Reuse the full deduplication key.
    """
    # A final browser turn has already been claimed by ID. Do not retain or
    # replay its content in the legacy speculative handoff cache.
    completed = "core_turns" in getattr(call, "extensions", {})

    def send(text):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout"
        return submit(service, text, audience_mode=audience, member_id=member,
                      session_id=None if completed else call.session_id, utterance=heard, wait_seconds=remaining)

    # Keep one bit on this call only. Never copy a guest utterance into
    # someone's private journal or treat a later match as retrospective consent.
    extensions = getattr(call, "extensions", None)
    if isinstance(extensions, dict) and audience in {"owner", "household_member"}:
        with _CHANGED:
            if extensions.get(_UNBOUND) and heard and prompt.endswith(heard):
                from eva.application.direct_contact import UNBOUND_TURN, mark_unbound_turn
                prompt = mark_unbound_turn(prompt, heard)
                if len(prompt.encode("utf-8")) > 4096:
                    prompt = UNBOUND_TURN + heard
                    if len(prompt.encode("utf-8")) > 4096:
                        return None, "message_too_long"
                del extensions[_UNBOUND]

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
            chain = _Chain(heard, heard)
            active.append(chain)
        else:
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
