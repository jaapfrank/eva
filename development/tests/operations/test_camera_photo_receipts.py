"""Synthetic Telegram receipts and local ring entries, without a camera or network."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
from eva.adapters.connectors.telegram import TelegramBotApiAdapter
from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.operations import camera_photo_receipts as receipts
from eva.operations.doorbell_tts_ring import notify_household_telegram


@pytest.fixture
def photo(tmp_path: Path, monkeypatch):
    root = tmp_path / "camera-snapshots"
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("EVA_CAMERA_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("EVA_TELEGRAM_PROACTIVE_CHAT_ID", raising=False)
    now = datetime.now(UTC).replace(microsecond=0)
    member = dict(member_id="resident-a", telegram_user_id=301, status="active", role="gezin")
    status = {"contract": "EvaHouseholdHeadState/v1", "members": [member]}
    state = tmp_path / "household-head-state.json"
    state.write_text(json.dumps(status))
    state.chmod(0o600)
    ring = CameraSnapshotRingBuffer(root)
    raw = b"\xff\xd8\xff" + b"synthetic-camera-data" * 25
    def add(data):
        frame = CameraSnapshot("camera.synthetic", "image/jpeg", data, now)
        return ring.record_snapshot(frame)["snapshot_id"]
    snap = add(raw)
    receipt = {"message_id": 41, "date": int(now.timestamp()), "chat": {"id": 301, "type": "private"},
               "from": {"is_bot": True, "id": 987654}, "photo": [{"file_unique_id": "example-file"}],
               "caption": "Private caption that must never be quoted."}
    message = {"message_id": 99, "date": int(now.timestamp()) + 15,
               "from": {"id": 301, "is_bot": False}, "chat": {"id": 301, "type": "private"},
               "text": "Wie is dat?", "reply_to_message": receipt}
    sends = []
    def send(_, method, payload, **kw):
        assert method == "sendPhoto"
        sends.append(payload["chat_id"])
        return receipt
    monkeypatch.setattr(TelegramBotApiAdapter, "_call", send)
    def notify(data=raw):
        return notify_household_telegram(bot_token="987654:synthetic", household_status=status,
                                         text=receipt["caption"], image_bytes=data, photo_root=root)
    def incoming():
        inbound, = TelegramBotApiAdapter._parse_updates([{"update_id": 1, "message": message}], bot_id="987654")
        return inbound
    def reply():
        return incoming().reply_context
    def lookup():
        quote = reply()
        assert quote is not None
        return receipts.lookup_camera_photo(quote.source_ref, member_id="resident-a",
                                            marker=quote.text, occurred_at=quote.occurred_at)
    return SimpleNamespace(root=root, now=now, member=member, status=status, state=state,
                           raw=raw, add=add, snap=snap, receipt=receipt, message=message,
                           sends=sends, notify=notify, reply=reply, lookup=lookup, incoming=incoming)


def test_exact_sent_frame_beats_latest_and_is_scoped_to_the_verified_resident(photo):
    p = photo
    assert p.notify() == 1
    other = p.add(p.raw + b"different")
    quote = p.reply()
    assert quote.source_ref == "telegram:301:41" and quote.selection is None
    assert receipts.is_camera_photo_marker(quote.text) and quote.text != receipts.UNLINKED_PHOTO
    assert p.snap not in quote.text and "example-file" not in quote.text
    assert other not in quote.text and p.receipt["caption"] not in quote.text
    assert quote.occurred_at == p.now.strftime("%Y-%m-%dT%H:%M:%SZ")
    def lookup(member="resident-a", ref=quote.source_ref, stamp=quote.occurred_at):
        return receipts.lookup_camera_photo(ref, member_id=member, marker=quote.text, occurred_at=stamp, photo_root=p.root)
    assert lookup() == p.snap
    assert not lookup("resident-b") and not lookup(ref="telegram:302:41") and not lookup(ref="telegram:301:42")
    assert not lookup(stamp="2001-01-01T00:00:00Z")
    assert p.sends == ["301"]
    index = p.root / receipts._FILE
    assert index.stat().st_mode & 0o777 == 0o600
    assert not any(token in index.read_text() for token in (
        "resident-a", "example-file", "Private caption", "telegram:301", "synthetic-camera-data"))
    assert len(list(p.root.glob("*.jpg"))) == 2


def test_receipt_replay_cannot_rebind_an_existing_message_and_register_is_bounded(photo, monkeypatch):
    p = photo
    monkeypatch.setattr(receipts, "_LIMIT", 2)
    assert p.notify() == 1
    index = p.root / receipts._FILE
    saved = index.read_bytes()
    other = p.raw + b"different"
    p.add(other)
    assert p.notify(other) == 1 and index.read_bytes() == saved
    assert p.lookup() == p.snap
    for number in (42, 43):
        p.receipt["message_id"] = number
        assert p.notify() == 1
    assert len(json.loads(index.read_bytes())) == 2
    p.receipt["message_id"] = 41
    assert receipts.is_camera_photo_marker(p.reply().text) and p.lookup() is None


@pytest.mark.parametrize("change", ["forward", "external", "sender_chat", "wrong_chat", "other_bot", "human", "future"])
def test_untrusted_reply_cannot_be_a_photo_reference(photo, change):
    p = photo
    assert p.notify() == 1
    if change == "forward":
        p.receipt["forward_origin"] = {"type": "user"}
    elif change == "external":
        p.message["external_reply"] = {"type": "user"}
    elif change == "sender_chat":
        p.receipt["sender_chat"] = {"id": 301}
    elif change == "wrong_chat":
        p.receipt["chat"]["id"] = 302
    elif change == "other_bot":
        p.receipt["from"]["id"] = 987655
    elif change == "human":
        p.receipt["from"] = {"id": 301, "is_bot": False}
    else:
        p.receipt["date"] = p.message["date"] + 1
    assert p.reply() is None


@pytest.mark.parametrize("change", ["missing", "member", "revoked", "ambiguous", "edit", "time", "corrupt", "permissions", "symlink"])
def test_known_bot_photo_with_lost_evidence_never_falls_back_to_newest(photo, change):
    p = photo
    assert p.notify() == 1
    frame = p.root / (p.snap + ".jpg")
    p.add(p.raw + b"different")
    if change == "missing":
        frame.unlink()
    elif change == "member":
        p.member["member_id"] = "resident-b"
    elif change == "revoked":
        p.member["status"] = "inactive"
    elif change == "ambiguous":
        p.status["members"].append(dict(p.member, member_id="resident-b"))
    elif change == "edit":
        p.receipt["photo"][0]["file_unique_id"] = "different"
    elif change == "time":
        p.receipt["date"] += 1
    elif change == "corrupt":
        frame.write_bytes(p.raw + b"changed")
    elif change == "permissions":
        (p.root / receipts._FILE).chmod(0o644)
    else:
        frame.rename(p.root / "elsewhere")
        frame.symlink_to(p.root / "elsewhere")
    p.state.write_text(json.dumps(p.status))
    assert receipts.is_camera_photo_marker(p.reply().text) and p.lookup() is None


def test_clarification_is_read_only_scoped_and_expires_at_five_minutes(photo, monkeypatch):
    p = photo
    assert p.notify() == 1
    def recent(seconds, chat="301", member="resident-a"):
        return receipts.has_recent_camera_photo(chat, member_id=member, now=p.now + timedelta(seconds=seconds))
    before = {f.name: f.stat().st_mtime_ns for f in p.root.iterdir()}
    assert recent(300) is True
    assert not recent(-1) and not recent(301) and not recent(0, "302") and not recent(0, member="resident-b")
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return p.now + timedelta(hours=73)
    monkeypatch.setattr(receipts, "datetime", Later)
    assert receipts.is_camera_photo_marker(p.reply().text) and p.lookup() is None
    assert before == {f.name: f.stat().st_mtime_ns for f in p.root.iterdir()}


def test_mismatched_delivery_or_frame_and_local_failure_do_not_trigger_resend(photo, monkeypatch):
    p = photo
    assert p.notify(p.raw + b"unrecorded") == 1
    assert receipts.is_camera_photo_marker(p.reply().text) and p.lookup() is None
    p.receipt["chat"]["id"] = 302
    assert p.notify() == 0
    p.receipt["chat"]["id"] = 301
    p.receipt["chat"]["type"] = "group"
    p.notify()
    p.receipt["chat"]["type"] = "private"
    assert receipts.is_camera_photo_marker(p.reply().text) and p.lookup() is None
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(CameraSnapshotRingBuffer, "_write_private_bytes", fail)
    assert p.notify() == 1
    assert p.sends == ["301"] * 4
    assert receipts.is_camera_photo_marker(p.reply().text) and p.lookup() is None


def test_concurrent_recipients_can_share_a_message_number_but_not_their_binding(photo):
    p = photo
    p.status["members"].append(dict(p.member, member_id="resident-b", telegram_user_id=302))
    p.state.write_text(json.dumps(p.status))
    alternate = p.raw + b"other"
    other_snap = p.add(alternate)

    def store(i):
        chat, member, payload = ("301", "resident-a", p.raw) if i % 2 else ("302", "resident-b", alternate)
        receipt = dict(p.receipt, chat={"id": int(chat), "type": "private"}, message_id=1 + i // 2)
        receipts.record_camera_photo(p.root, member, chat, "987654", receipt, payload)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(store, range(16)))
    assert len(json.loads((p.root / receipts._FILE).read_text())) == 16
    for number in range(1, 9):
        def read(chat, member):
            receipt = dict(p.receipt, chat={"id": int(chat)}, message_id=number)
            marker = receipts.photo_reference(receipt, "987654")
            return receipts.lookup_camera_photo(f"telegram:{chat}:{number}", member_id=member, marker=marker)
        assert read("301", "resident-a") == p.snap
        assert read("302", "resident-b") == other_snap
        assert not read("301", "resident-b")


def test_private_ingress_replay_is_stable_across_delivery_revocation_and_eviction(photo, monkeypatch):
    p = photo
    def admitted():
        return PostgresTelegramIngressStore._message_data(p.incoming(), principal_id="resident-a")
    before = admitted()
    assert before["reply_context_sha256"] and not p.lookup()
    p.notify()
    assert admitted() == before and p.lookup() == p.snap
    p.member["status"] = "inactive"
    p.state.write_text(json.dumps(p.status))
    assert admitted() == before and not p.lookup()
    (p.root / receipts._FILE).unlink()
    (p.root / (p.snap + ".jpg")).unlink()
    monkeypatch.setattr(receipts, "_read", lambda *a: pytest.fail("Ingress must not read the register"))
    assert admitted() == before


def test_requested_photo_uses_the_same_receipt_and_requires_exact_file_marker(photo):
    p = photo
    sender = TelegramBotApiAdapter(bot_token="987654:synthetic")
    assert sender.bot_id == "987654"
    callback = receipts.outbound_callback("301", p.raw, sender.bot_id)
    assert callback is not None
    sender.send_photo_bytes("301", filename="camera.jpg", raw_bytes=p.raw,
                            reply_to_message_id=1, on_receipt=callback)
    quote = p.reply()
    assert p.lookup() == p.snap
    for marker in (receipts.UNLINKED_PHOTO, receipts.photo_reference(p.receipt, "987655"), "bad"):
        assert not receipts.lookup_camera_photo(quote.source_ref, member_id="resident-a", marker=marker)
    assert receipts.outbound_callback("301", p.raw, None) is None
    assert receipts.outbound_callback("302", p.raw, sender.bot_id) is None
    p.receipt["photo"] = [{"file_id": "unverified"}]
    assert p.reply().text == receipts.UNLINKED_PHOTO and not p.lookup()


def test_requested_callback_rechecks_resident_before_writing(photo):
    p = photo
    callback = receipts.outbound_callback("301", p.raw, "987654")
    assert callback is not None
    p.member["member_id"] = "resident-b"
    p.state.write_text(json.dumps(p.status))
    callback(p.receipt)
    assert not (p.root / receipts._FILE).exists()
