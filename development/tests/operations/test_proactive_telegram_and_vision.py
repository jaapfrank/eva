"""Unit tests for quiet-hours-aware proactive Telegram delivery & Telegram camera photo vision (#5)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
from eva.application.conversation import ConversationActionCall
from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions, SEND_CAMERA_PHOTO
from eva.operations.appliance_setup import ApplianceSetupService


def _make_service(tmp_path: Path) -> ApplianceSetupService:
    svc = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=False,
    )
    state = svc._load_state()
    state["modules"]["telegram"]["enabled"] = True
    svc._save_state(state)
    tok = svc._secrets_dir() / "telegram-bot-token"
    tok.parent.mkdir(parents=True, exist_ok=True)
    tok.write_text("00000000:TEST_SYNTHETIC_BOT_TOKEN\n", encoding="utf-8")
    svc._write_telegram_bindings("123456789", state["ids"])
    return svc


def test_proactive_telegram_respects_quiet_hours_active_screen_dedup_and_cooldown(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    sent_calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_post(_token: str, method: str, body: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        _ = timeout
        sent_calls.append((method, dict(body)))
        return {"ok": True}

    svc._telegram_api_post = _fake_post  # type: ignore[method-assign]
    tz = ZoneInfo("Europe/Amsterdam")

    # 1. Quiet hours (23:15 & 06:00) -> blocked
    r_night = svc.deliver_proactive_telegram_to_owner(
        "Nachtelijk inzicht",
        now_local=datetime(2026, 12, 1, 23, 15, tzinfo=tz),
    )
    assert r_night["sent"] is False
    assert r_night["reason"] == "quiet_hours"

    r_early = svc.deliver_proactive_telegram_to_owner(
        "Vroeg inzicht",
        now_local=datetime(2026, 12, 2, 6, 0, tzinfo=tz),
    )
    assert r_early["sent"] is False
    assert r_early["reason"] == "quiet_hours"

    # 2. Active web/UniFi voice screen -> do not double-ping Telegram
    svc._record_active_voice_client("kiosk_unifi21")
    r_active = svc.deliver_proactive_telegram_to_owner(
        "Ik heb iets gevonden",
        now_local=datetime(2026, 12, 1, 14, 0, tzinfo=tz),
    )
    assert r_active["sent"] is False
    assert r_active["reason"] == "active_voice_screen"

    # Clear active voice screen
    svc._active_voice_client_id = ""

    # 3. Daytime delivery succeeds
    r_ok = svc.deliver_proactive_telegram_to_owner(
        "De achtergrondaanpassing is gelukt en getest.",
        now_local=datetime(2026, 12, 1, 14, 0, tzinfo=tz),
    )
    assert r_ok["sent"] is True
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == "sendMessage"
    assert sent_calls[0][1]["chat_id"] == 123456789

    # 4. Exact duplicate is suppressed
    r_dup = svc.deliver_proactive_telegram_to_owner(
        "De achtergrondaanpassing is gelukt en getest.",
        now_local=datetime(2026, 12, 1, 16, 0, tzinfo=tz),
    )
    assert r_dup["sent"] is False
    assert r_dup["reason"] == "duplicate"

    # 5. Cooldown suppresses rapid second message (10 min later < 30 min cooldown)
    r_cd = svc.deliver_proactive_telegram_to_owner(
        "Nog een tweede gedachte 10 minuten later.",
        now_local=datetime(2026, 12, 1, 14, 10, tzinfo=tz),
    )
    assert r_cd["sent"] is False
    assert r_cd["reason"] == "cooldown"

    # 6. After cooldown (>30 min) a new message is delivered
    r_ok2 = svc.deliver_proactive_telegram_to_owner(
        "Nog een tweede gedachte na rustpauze.",
        now_local=datetime(2026, 12, 1, 14, 40, tzinfo=tz),
    )
    assert r_ok2["sent"] is True
    assert len(sent_calls) == 2


def test_telegram_send_camera_photo_attaches_automatic_vision_summary(tmp_path: Path) -> None:
    buf = CameraSnapshotRingBuffer(tmp_path / "camera-snapshots")
    snap = CameraSnapshot(
        entity_id="camera.tuin",
        content_type="image/jpeg",
        data=b"\xff\xd8\xff\xe0FAKEJPEG",
        retrieved_at=datetime.now(UTC),
    )
    buf.record_snapshot(snap, area_id="tuin", camera_label="Tuin", source_kind="event")

    class _StubVision:
        def analyze_frame(self, data: bytes, *, media_type: str, focus_hint: str) -> Any:
            assert data.startswith(b"\xff\xd8")
            assert media_type == "image/jpeg"
            assert focus_hint
            return SimpleNamespace(summary_nl="Rustige achtertuin met een fiets tegen de schutting.")

    fake_runtime = SimpleNamespace(
        owner_principal_id="principal_owner",
        _holostage_vision=None,
    )
    actions = CameraPhotoConversationActions(
        lambda: fake_runtime,
        buffer_factory=lambda: buf,
    )
    actions._vision_bridge = lambda _rt: _StubVision()  # type: ignore[method-assign]

    turn = SimpleNamespace(
        principal_id="principal_owner",
        conversation_id="telegram:123456789",
        message_id="tg_msg_99",
        channel="telegram",
        scope="private",
        surface="private_chat",
    )
    call = ConversationActionCall(
        call_id="c1",
        name=SEND_CAMERA_PHOTO.name,
        arguments={"operation": "send_photo", "source_mode": "recent_event", "area_or_hint": "tuin"},
    )
    actions.available_for = lambda _t: True  # type: ignore[method-assign]
    receipt = actions.execute(turn, call)
    assert receipt.output["status"] == "telegram_photo_queued"
    assert receipt.output["vision_summary_nl"] == "Rustige achtertuin met een fiets tegen de schutting."
    snap_meta = receipt.output["snapshot"]
    assert isinstance(snap_meta, dict)
    assert snap_meta["scene_description"] == "Rustige achtertuin met een fiets tegen de schutting."
