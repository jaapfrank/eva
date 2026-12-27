"""Short-lived owner choices for a single verified website control.

The scheduler binds 'site' to owner, chat, authority, installation and the exact
URL. Store only opaque fingerprints under the same local encryption as readings.
A website, model or tool argument cannot mint this approval.
"""
from __future__ import annotations

import re
import secrets
import time

from eva.operations import website_session as session

_DAYS = 30 * 86400
_INITIAL = "0" * 32


def _path(pin):
    return session._profile(pin).with_suffix(".permissions")


def _state(pin) -> dict:
    path = _path(pin)
    if not path.exists():
        return dict(version=_INITIAL, entries={}, revoked={})
    data = session._load(path)
    if not re.fullmatch("[a-f0-9]{32}", data["version"]):
        raise ValueError("Invalid permission record")
    return data


def _entries(state, profile, now):
    return {k: v for k, v in state["entries"].items()
            if v.get("profile") == profile and now < v["until"] <= now + _DAYS
            and re.fullmatch("[a-f0-9]{64}", k)}


def bind(site, profile, explicit):
    state = _state({"site": site})
    allowed = sorted(_entries(state, profile, time.time())) if profile and explicit else []
    return {"version": state["version"], "allowed": allowed}


def active(pin, profile):
    binding = pin.get("permission")
    if not binding or profile != pin.get("reuse"):
        return []
    state = _state(pin)
    if state["version"] != binding["version"]:
        return []
    return sorted(set(binding["allowed"]) & _entries(state, profile, time.time()).keys())


def _validate(pin, profile, mode, signature):
    state = _state(pin)
    binding = pin.get("permission")
    if state["version"] != (binding["version"] if binding else _INITIAL):
        raise ValueError("Permission was revoked")
    if mode == "once" and not signature:
        return
    if not binding or mode not in {"remember", "reuse"} or not re.fullmatch("[a-f0-9]{64}", signature):
        raise ValueError("Invalid edit decision")
    if mode == "reuse" and signature not in active(pin, profile):
        raise ValueError("Permission no longer active")


def current(pin, profile, mode, signature):
    _validate(pin, profile, mode, signature)
    return True


def claim(pin, profile, mode, signature, mark):
    # Serialized with revocation. Never hold this lock while awaiting Chromium,
    # user interaction or a database query.
    with session._exclusive(_path(pin)):
        _validate(pin, profile, mode, signature)
        mark()


def remember(pin, doc):
    """Promote a local choice only after a successful independent readback."""
    signature = doc.get("remember")
    if not signature or doc.get("changed") is not True:
        return
    profile = doc["profile"]
    with session._exclusive(_path(pin)):
        state = _state(pin)
        if state["version"] != pin["permission"]["version"]:
            return  # Revocation while reading back wins, including after a restart.
        _validate(pin, profile, "remember", signature)
        entries = _entries(state, profile, time.time())
        if signature in entries:
            return  # Reconfirming admission never extends the original expiry.
        if len(entries) >= 32:
            del entries[min(entries, key=lambda k: entries[k]["until"])]
        entries[signature] = {"profile": profile, "until": int(doc["confirmed_at"]) + _DAYS}
        session._save(_path(pin), dict(state, entries=entries))


def revoke(site, source):
    pin = {"site": site}
    with session._exclusive(_path(pin)):
        state = _state(pin)
        if source in state["revoked"]:
            return state["revoked"][source]
        had_grant = bool(_entries(state, session.approved(pin), time.time()))
        status = "revoked" if had_grant else "not_granted"
        # Save revocation and its replay receipt together. Rotate even if a
        # first local opt-in is still in flight, so it cannot later be promoted.
        revoked = dict(list(state["revoked"].items())[-63:])
        revoked[source] = status
        session._save(_path(pin), dict(version=secrets.token_hex(16), entries={}, revoked=revoked))
        return status
