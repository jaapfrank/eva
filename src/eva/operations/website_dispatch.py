"""Bound each website save to the same decision and a verified preceding stage."""
from __future__ import annotations

import os
import time

from eva.contracts.canonical_json import canonical_sha256
from eva.operations import website_permission as permissions, website_session as session


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verified_count(work_id, pin):
    """Only count independently read-back fields under the original pinned operation."""
    try:
        item = session._item(work_id)
        receipt = session._load(item.with_suffix(".progress"))
        session._require(receipt["pin"] == canonical_sha256(pin) and item.with_suffix(".sent").is_file())
        count = len(pin["action"]["steps"])
        mask = receipt["mask"]
        session._require(type(mask) is int and 2 <= count <= 8 and 0 < mask < 1 << count)
        return mask.bit_count()
    except Exception:  # noqa: BLE001 - never guess at progress or expose local data on a failed job
        return 0


class Dispatch:
    """One live driver per group. A lost driver cannot resume or replay a write."""

    def __init__(self, item, pin, profile, valid):
        self.sent = item.with_suffix(".sent")
        self.progress = item.with_suffix(".progress")
        session._require(not self.sent.exists() and not self.progress.exists())
        self.pin, self.profile, self.valid = pin, profile, valid
        self.known = permissions.active(pin, profile) if profile == pin.get("reuse") else []
        self.limit = len(pin["action"].get("steps", [pin["action"]]))
        session._require(1 <= self.limit <= 8)
        self.writes = self.mask = 0
        self.pending = self.failed = False
        self.identity = None
        self.marker = None
        self.decision: dict = {}

    def _mark(self):
        if self.writes:
            self._check_marker()
            return
        # The marker lasts beyond the reading TTL. Never open it for rewriting.
        with self.sent.open("xb") as file:
            os.fchmod(file.fileno(), 0o600)
            os.fsync(file.fileno())
            self.marker = os.fstat(file.fileno())
        _sync(self.sent.parent)

    def _check_marker(self):
        session._require(self.marker is not None and os.path.samestat(self.marker, self.sent.lstat()))

    def _live(self):
        session._require(not session._stopped() and self.valid())
        session._require(not session._stopped() and time.time() < self.pin["expires"])
        session._require(session.approved(self.pin) == self.pin["previous"])

    def _permit(self, mode, signature):
        session._require(not self.pending and self.writes < self.limit and self.mask.bit_count() < self.limit)
        session._require(self.identity is None or self.identity == (mode, signature))
        session._require(mode != "reuse" or signature in self.known)
        self._live()
        # Check the permission under the revocation lock for every stage.
        permissions.claim(self.pin, self.profile, mode, signature, self._mark)
        self._live()
        session._require(permissions.current(self.pin, self.profile, mode, signature))
        if not self.writes:
            self.identity = (mode, signature)
            if mode == "remember":
                self.decision.update(remember=signature, confirmed_at=int(time.time()))
            elif mode == "reuse":
                self.decision["automatic"] = True
        self.writes += 1
        self.pending = True

    def _record(self, mask):
        # A receipt is evidence for one preceding write, never an authorization.
        session._require(self.pending and self.limit > 1 and type(mask) is int)
        session._require(0 < mask < 1 << self.limit and not self.mask & mask)
        self._check_marker()
        self.mask |= mask
        session._save(self.progress, {"pin": canonical_sha256(self.pin), "mask": self.mask})
        _sync(self.progress)
        _sync(self.progress.parent)
        self.pending = False

    def authorize(self, mode="once", signature=""):
        session._require(not self.failed)
        self.failed = True
        if mode == "verified":
            self._record(signature)
        else:
            self._permit(mode, signature)
        self.failed = False
        return True

    def finish(self):
        # Existing atomic forms return their entire proof in one final message.
        # Once the driver has sent a stage receipt, every write needs one.
        session._require(not self.failed and not (self.pending and self.mask))
        return bool(self.writes), self.decision
