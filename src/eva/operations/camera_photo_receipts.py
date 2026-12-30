"""Bind private Telegram delivery receipts to existing local camera frames.

Only hashes and timestamps are retained. The source of a reply is the exact
message, never its caption, a user-supplied snapshot ID or the newest frame.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.adapters.local_tokenizer import native_text

UNLINKED_PHOTO = "Camerafoto van Eva (geen geldige koppeling)"
_FILE = ".telegram-camera-receipts.json"
_LIMIT = 256
_REF = re.compile(r"telegram:([1-9][0-9]{0,15}):([1-9][0-9]{0,18})")
_INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)


def _hash(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _read(path: Path, maximum: int = 262144) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.getuid() or info.st_size > maximum):
            raise ValueError("invalid private file")
        return stream.read(maximum + 1)


def _root(ring: CameraSnapshotRingBuffer) -> Path:
    root = ring.directory
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError("invalid camera directory")
    return root


def resident_id(status: dict, chat_id: str) -> str | None:
    return native_text().camera_resident(status, chat_id)


def _current(root: Path, chat_id: str) -> str | None:
    # Never seed default household members or repair settings during a lookup.
    state = json.loads(_read(root.parent / "household-head-state.json", 1048576))
    if state.get("contract") != "EvaHouseholdHeadState/v1":
        return None
    return resident_id(state, chat_id)


def _rows(root: Path, now: int, ttl: int) -> list[dict]:
    try:
        rows = json.loads(_read(root / _FILE))
    except FileNotFoundError:
        return []
    return native_text().camera_receipts(rows, now, ttl, _LIMIT)


def _snapshot(ring: CameraSnapshotRingBuffer, row: dict, now: int) -> str | None:
    # The ring's public get_snapshot also evicts old frames. This lookup must be
    # read-only, including on an expired reference or when the index is missing.
    root, digest = ring.directory, row["sha256"]
    if not re.fullmatch("[a-f0-9]{64}", digest):
        return None
    index = json.loads(_read(root / "index.json", 1048576))
    selected = native_text().camera_receipt_image(index, row, now, ring.max_items, ring.ttl_seconds)
    if selected is None:
        return None
    snap, name = selected
    return snap if hashlib.sha256(_read(root / name, 2097152)).hexdigest() == digest else None


def record_camera_photo(photo_root: Path, member_id: str, chat_id: str, bot_id: str,
                        receipt: dict, raw_bytes: bytes) -> None:
    """Best effort after successful sendPhoto. Never retry a send for a local failure."""
    try:
        now = int(datetime.now(UTC).timestamp())
        row = native_text().camera_delivery(receipt, member_id, chat_id, bot_id, now, _hash)
        if not member_id or not row:
            return
        ring = CameraSnapshotRingBuffer(photo_root)
        root = _root(ring)
        if _current(root, chat_id) != member_id:
            return
        row["sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        with ring._locked():
            rows = _rows(root, now, ring.ttl_seconds)
            if any(r["ref"] == row["ref"] for r in rows) or not _snapshot(ring, row, now):
                return
            body = json.dumps([row, *rows][:_LIMIT], separators=(",", ":")).encode()
            ring._write_private_bytes(root / _FILE, body)
    except _INVALID:
        return


def outbound_callback(chat_id: str, raw_img: bytes, bot_id: str | None) -> Callable[[dict], None] | None:
    """Capture a requested photo's private recipient before sending, then recheck on receipt."""
    try:
        if (not isinstance(bot_id, str) or not re.fullmatch("[1-9][0-9]{0,15}", bot_id)
                or not re.fullmatch("[1-9][0-9]{0,15}", chat_id)):
            return None
        root = _root(CameraSnapshotRingBuffer())
        member = _current(root, chat_id)
        if member:
            return partial(record_camera_photo, root, member, chat_id, bot_id, raw_bytes=raw_img)
    except _INVALID:
        pass
    return None


def lookup_camera_photo(source_ref: str, *, member_id: str, marker: str, photo_root: Path | None = None,
                        occurred_at: str | None = None) -> str | None:
    """Authority comes from the current receipt and ring, never the marker alone."""
    try:
        match = _REF.fullmatch(source_ref)
        if not match or not member_id:
            return None
        chat = match[1]
        ring = CameraSnapshotRingBuffer(photo_root)
        root = _root(ring)
        if _current(root, chat) != member_id:
            return None
        now = int(datetime.now(UTC).timestamp())
        ref = _hash(source_ref)
        row = native_text().camera_link(_rows(root, now, ring.ttl_seconds), ref, _hash(chat, member_id), False)
        if row is None:
            return None
        if marker != _marker(source_ref, row["file"]):
            return None
        if occurred_at is not None and occurred_at != _stamp(row["sent"]):
            return None
        return _snapshot(ring, row, now)
    except _INVALID:
        return None


def _stamp(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _marker(source_ref: str, file_digest: str) -> str:
    return f"Camerafoto van Eva (referentie {_hash(source_ref, file_digest)})"


def is_camera_photo_marker(text: str) -> bool:
    return text == UNLINKED_PHOTO or bool(re.fullmatch(r"Camerafoto van Eva \(referentie [a-f0-9]{64}\)", text))


def photo_reference(source: dict, bot_id: str) -> str:
    """Pure provider identity: retries must hash identically even after eviction or revocation."""
    try:
        return native_text().camera_reference(source, bot_id, _hash)
    except _INVALID:
        return UNLINKED_PHOTO


def adjacent_camera_photo(message_ref: str, *, member_id: str, now: datetime, occurred_at: str):
    """Match one exact private delivery immediately before this message, never a latest frame."""
    from eva.application.conversation_reply import ConversationReplyContext
    try:
        match = _REF.fullmatch(message_ref)
        if not member_id or not match or now.tzinfo is None or int(match[2]) < 2:
            return None
        chat = match[1]
        previous = f"telegram:{chat}:{int(match[2]) - 1}"
        ring = CameraSnapshotRingBuffer()
        root = _root(ring)
        if _current(root, chat) != member_id:
            return None
        when = int(now.timestamp())
        recipient = _hash(chat, member_id)
        row = native_text().camera_link(_rows(root, when, 120), _hash(previous), recipient, True)
        if row is None:
            return None
        sent = _stamp(row["sent"])
        if not sent <= occurred_at <= _stamp(when) or not _snapshot(ring, row, when):
            return None
        return ConversationReplyContext(previous, _marker(previous, row["file"]), sent)
    except _INVALID:
        return None


def has_recent_camera_photo(chat_id: str, *, member_id: str, now: datetime) -> bool:
    """A clarification hint only. Never infer which frame a person intended."""
    try:
        if not member_id or now.tzinfo is None or not re.fullmatch("[1-9][0-9]{0,15}", chat_id):
            return False
        ring = CameraSnapshotRingBuffer()
        root = _root(ring)
        if _current(root, chat_id) != member_id:
            return False
        when = int(now.timestamp())
        recipient = _hash(chat_id, member_id)
        return any(r["recipient"] == recipient and _snapshot(ring, r, when)
                   for r in _rows(root, when, 300))
    except _INVALID:
        return False
