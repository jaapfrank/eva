"""Foreground Owner Camera Snapshot Lookup & Outbound Photo Delivery Tool."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Callable

from eva.data_paths import runtime_data_dir
from eva.adapters.local_tokenizer import native_text
from eva.adapters.connectors.camera_snapshot_buffer import (
    CameraSnapshotRingBuffer,
    capture_live_configured_camera,
    discover_configured_cameras,
)
from eva.adapters.model.holostage_vision import HoloStageVisionBridge
from eva.application.conversation import (
    ConversationActionReceipt,
    ConversationConflict,
    ConversationToolDescriptor,
)
from eva.application.holostage import HoloStageManager
from eva.application.outbound_media_claims import queue_telegram_outbound_photo as queue_telegram_outbound_photo

_JSON_MTIME_CACHE_LOCK = threading.Lock()
_JSON_MTIME_CACHE: dict[str, tuple[int, int, Any]] = {}


def _read_json_mtime_cached(path: Path) -> Any:
    try:
        if path.is_symlink():
            return None
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    with _JSON_MTIME_CACHE_LOCK:
        hit = _JSON_MTIME_CACHE.get(key)
        if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2]
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    with _JSON_MTIME_CACHE_LOCK:
        if len(_JSON_MTIME_CACHE) >= 64:
            _JSON_MTIME_CACHE.pop(next(iter(_JSON_MTIME_CACHE)))
        _JSON_MTIME_CACHE[key] = (st.st_mtime_ns, st.st_size, parsed)
    return parsed

SEND_CAMERA_PHOTO = ConversationToolDescriptor(
    name="send_camera_photo",
    description=(
        "Use inspect_camera to look at one connected camera, inspect_all_cameras for all or other cameras "
        "(andere, overige), list_snapshots for camera inventory and recent images, send_photo for an attachment. "
        "Use enroll_face only for explicit owner requests to remember a face. Photo corrections require the "
        "verified original snapshot, never a live or latest replacement."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["send_photo", "list_snapshots", "inspect_camera", "inspect_all_cameras", "enroll_face"],
            },
            "source_mode": {
                "type": ["string", "null"],
                "enum": ["auto", "recent_event", "live", None],
            },
            "camera_entity_id": {"type": ["string", "null"], "maxLength": 120},
            "area_or_hint": {"type": ["string", "null"], "maxLength": 120},
            "snapshot_id_or_sha256": {"type": ["string", "null"], "maxLength": 80},
            "prompt": {"type": ["string", "null"], "maxLength": 280},
            "person_name": {"type": ["string", "null"], "maxLength": 64},
            "person_role": {"type": ["string", "null"], "maxLength": 32},
        },
        "required": ["operation"],
        "additionalProperties": False,
    },
    completion_guidance=(
        "Report each camera and observation in Dutch. Never invent details or infer identity from looks, "
        "clothing or location. Local similarity is fallible, not a probability. Explain missed matches with "
        "image dimensions and face counts. For telegram_photo_queued mention the attachment and any "
        "vision_summary_nl. Report unavailable cameras honestly."
    ),
)


class CameraPhotoConversationActions:
    """Owner-only foreground camera snapshot lookup & Telegram/HoloStage photo sender."""

    supports_indexed_steps = True
    action_names = (SEND_CAMERA_PHOTO.name,)

    def __init__(
        self,
        runtime_loader: Callable[[], Any],
        *,
        buffer_factory: Callable[[], CameraSnapshotRingBuffer] = CameraSnapshotRingBuffer,
    ) -> None:
        self._runtime_loader = runtime_loader
        self._buffer_factory = buffer_factory

    @staticmethod
    def _is_verified_household_member(turn: Any) -> bool:
        conv_id = str(getattr(turn, "conversation_id", ""))
        pid = str(getattr(turn, "principal_id", ""))
        is_legacy_room_member = conv_id.startswith("household:member:") and pid.startswith("household-member:")
        if not is_legacy_room_member and (not pid or not conv_id.startswith(("telegram:", "voice:room:"))):
            return False
        try:
            from eva.application.household_head_settings import HouseholdHeadSettings

            hh = HouseholdHeadSettings()
            if not hh.state_file.is_file():
                return is_legacy_room_member
            ctx = hh.build_turn_context(principal_id=pid, conversation_id=conv_id)
            return bool(ctx.get("allowed") and ctx.get("speaker_role") == "gezin")
        except Exception:
            return False

    def available_for(self, turn: Any) -> bool:
        runtime = self._runtime_loader()
        if runtime is None or getattr(turn, "project_id", None) is not None:
            return False
        if getattr(turn.audience, "kind", None) != "private_person":
            return False
        conv_id = str(getattr(turn, "conversation_id", ""))
        if conv_id.startswith("household:guest:") or ":-" in conv_id:
            return False
        if self._is_verified_household_member(turn):
            return True
        service = getattr(runtime, "_delegated_work_owner_service", None)
        if service is not None:
            return bool(service.available_for(turn))
        owner_id = getattr(runtime, "_dashboard_owner_principal_id", None)
        return bool(owner_id and getattr(turn, "principal_id", None) == owner_id)

    def _is_privacy_shield_active(self, runtime: Any, now: datetime) -> bool:
        try:
            mgr = getattr(runtime, "_holostage_manager", None)
            if not isinstance(mgr, HoloStageManager):
                mp_dir = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
                if not mp_dir:
                    return False
                mgr = HoloStageManager(Path(mp_dir))
            return bool(mgr.biometrics.is_privacy_shield_active(now=now)[0])
        except Exception:
            return False

    def _vision_bridge(self, runtime: Any) -> HoloStageVisionBridge | None:
        existing = getattr(runtime, "_holostage_vision", None)
        if isinstance(existing, HoloStageVisionBridge):
            return existing
        try:
            return HoloStageVisionBridge.from_runtime_settings()
        except Exception:
            return None

    def _discover_all_cameras(self) -> list[dict[str, Any]]:
        cams = list(discover_configured_cameras())
        try:
            from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

            mp_dir = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
            rt_root = Path(mp_dir).parents[1] if mp_dir and len(Path(mp_dir).parents) >= 2 else runtime_data_dir()
            if rt_root.is_dir():
                native_text().camera_merge(cams, UniversalIntegrationHub(rt_root))
        except Exception:
            pass
        return cams

    def _upgrade_snapshot_highres(
        self, snap: Any, area_lbl: str, *, hint: str = ""
    ) -> tuple[Any, str, bool]:
        """Upgrade low-resolution (<1280x720) HA proxy frames via configured UniFi Protect high-res capture."""
        return native_text().camera_upgrade(snap, area_lbl, hint, datetime.now(UTC))

    def _inspect_snapshot_with_face_and_vision(
        self,
        snap: Any,
        area_lbl: str,
        *,
        vision: HoloStageVisionBridge,
        buf: CameraSnapshotRingBuffer,
        prompt_q: str | None,
        hint: str = "",
        now: datetime,
    ) -> dict[str, Any]:
        """Upgrade low-res frame, run local ArcFace first, then run scene-only cloud vision."""
        selected, label, upgraded = self._upgrade_snapshot_highres(snap, area_lbl, hint=hint)
        return native_text().camera_observe(selected, snap, label, upgraded, vision, buf, now, prompt_q)

    def _capture_any_camera(
        self,
        all_cams: list[dict[str, Any]],
        *,
        camera_entity_id: str | None = None,
        area_or_hint: str | None = None,
    ) -> tuple[Any, str]:
        from eva.adapters.connectors.camera_snapshot_buffer import _match_camera_entry
        from eva.adapters.connectors.home_assistant_camera import CameraSnapshot

        matched = _match_camera_entry(all_cams, (camera_entity_id or "").strip(), (area_or_hint or "").strip())
        if matched is not None and str(matched.get("camera_entity_id", "")).startswith("protect:"):
            from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

            eid = str(matched["camera_entity_id"])
            _, sid, cam_uuid = eid.split(":", 2)
            mp_dir = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
            rt_root = Path(mp_dir).parents[1] if mp_dir and len(Path(mp_dir).parents) >= 2 else runtime_data_dir()
            hub = UniversalIntegrationHub(rt_root)
            cfg = hub._load_service_cfg(sid)
            if not cfg:
                raise RuntimeError("UniFi Protect configuratie niet gevonden")
            user, secret = hub._get_credentials(sid)
            hdrs = hub._unifi_headers(cfg, user, secret)
            hdrs["Accept"] = "image/jpeg, */*"
            base_url = str(cfg["base_url"]).rstrip("/")
            verify_tls = bool(cfg.get("verify_tls", False))
            for p in (
                f"/proxy/protect/integration/v1/cameras/{cam_uuid}/snapshot",
                f"/proxy/protect/api/cameras/{cam_uuid}/snapshot?force=true",
            ):
                st, r_hdrs, raw = hub._http_request(base_url, "GET", p, headers=hdrs, verify_tls=verify_tls)
                if st == 200 and len(raw) > 512:
                    ct = (r_hdrs.get("content-type") or "image/jpeg").split(";", 1)[0].strip() or "image/jpeg"
                    safe_eid = f"camera.protect_{re.sub(r'[^a-z0-9_]+', '_', cam_uuid.lower()).strip('_')}"
                    lbl = str(matched.get("label") or cam_uuid)
                    return CameraSnapshot(safe_eid, ct, raw, datetime.now(UTC)), lbl
            raise RuntimeError("UniFi Protect snapshot mislukt")

        if matched is None:
            raise RuntimeError("no matching configured camera discovered")
        return capture_live_configured_camera(
            camera_entity_id=camera_entity_id, area_or_hint=area_or_hint, inventory=[matched],
        )

    def active_context(self, turn: Any) -> tuple[Any, ...]:
        if not self.available_for(turn):
            return ()
        runtime = self._runtime_loader()
        now = datetime.now(UTC)
        if self._is_privacy_shield_active(runtime, now.replace(microsecond=0)):
            return ()
        lines: list[str] = []
        # 1. Recent camera observations across Stage / Core
        try:
            recent = self._buffer_factory().list_recent(limit=6, now=now)
            from eva.bootstrap.recent_observations import recent_scenes
            lines.extend(recent_scenes(recent, now))
        except Exception:
            pass

        # Resolve the shared model-providers directory for the knowledge bank and camera buffer.
        mp_dir_raw = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
        mp_dir = Path(mp_dir_raw) if mp_dir_raw else (runtime_data_dir() / "work" / "model-providers")
        if not mp_dir.is_dir():
            try:
                buf_parent = Path(self._buffer_factory()._storage_dir).parent
                if buf_parent.is_dir():
                    mp_dir = buf_parent
            except Exception:
                pass

        service = getattr(runtime, "_delegated_work_owner_service", None)
        owner_id = getattr(runtime, "_dashboard_owner_principal_id", None)
        is_owner_turn = bool(
            (service is not None and service.available_for(turn))
            or (owner_id and getattr(turn, "principal_id", None) == str(owner_id))
        )

        if is_owner_turn:
            from eva.bootstrap.recent_observations import recent_notice
            lines.extend(recent_notice(getattr(turn, "text", "") or "",
                _read_json_mtime_cached(mp_dir / "proactive-inbox.json"), now))

        # Private person context comes from Core's current scoped sources.
        # Cached camera context cannot attest to corrections or erasure.

        # 3. Direct verbatim recall from Gezins-Kennisbank (`knowledge-bank.json`)
        try:
            kb_file = mp_dir / "knowledge-bank.json"
            kb_raw = _read_json_mtime_cached(kb_file)
            if isinstance(kb_raw, dict):
                kb_items = kb_raw.get("items")
                if isinstance(kb_items, dict) and kb_items:
                    lines.extend(native_text().camera_context(kb_items, str(getattr(turn, "text", "") or "")))
        except Exception:
            pass

        # 4. Verified saved custom skills (`custom-capabilities/*.json`) bridged into Living Core awareness
        try:
            caps_dir = mp_dir / "custom-capabilities"
            if is_owner_turn and caps_dir.is_dir():
                from eva.operations.mcp_plugins.skill_hints import skill_context
                hint = skill_context(caps_dir, turn)
                if hint:
                    lines.append(hint)
        except Exception:
            pass

        # 4b. Hermes On-Demand Learned Skills Library (`learned-skills-index.json` + trigger-matched `.md` only)
        try:
            from eva.operations.hermes_working_memory import HermesWorkingMemoryStore

            lines.extend(HermesWorkingMemoryStore(mp_dir).iter_prompt_skill_lines(
                str(getattr(turn, "text", "") or "")
            ))
        except Exception:
            pass

        for name in ("family-board", "creations-index"):
            if len(lines) >= 18:
                break
            try:
                raw = _read_json_mtime_cached(mp_dir / f"{name}.json")
                if isinstance(raw, dict) and (line := native_text().camera_context_note(raw, name == "family-board")):
                    lines.append(line)
            except Exception:
                pass

        return tuple(lines[:18])

    def conversation_instructions(self, turn: Any, available_names: tuple[str, ...]) -> tuple[str, ...]:
        if SEND_CAMERA_PHOTO.name not in available_names or not self.available_for(turn):
            return ()
        extra: list[str] = [
            "Gebruik send_camera_photo voor cameravragen voordat je meldt dat beeld niet beschikbaar is.",
        ]
        if "maak_en_publiceer_creatie" in available_names:
            extra.append(
                "Praktische uitvoering: voer duidelijke verzoeken direct uit met je beschikbare tools "
                "(zonder onnodige tussenmenu's); zoek ontbrekende lokale details zelf op via je tools; "
                "delegeer zware meerstaps broncode-analyses via `start_digital_work` zodat spraak vlot blijft; "
                "en blijf daarbij altijd warm, natuurlijk en in jouw eigen karakterstem."
            )
        return tuple(extra)

    def contact_reply_allowed(self, turn: Any, receipt: ConversationActionReceipt) -> bool:
        return receipt.call.name in self.action_names and self.available_for(turn)

    def pending(self, turn: Any, *, step_index: int = 0) -> None:
        _ = (turn, step_index)
        return None

    def execute(self, turn: Any, call: Any, *, step_index: int = 0) -> ConversationActionReceipt:
        _ = step_index
        if call.name not in self.action_names or not self.available_for(turn):
            raise ConversationConflict("Camera photo access requires private owner authority")

        runtime = self._runtime_loader()
        is_hh_member = self._is_verified_household_member(turn)
        service = getattr(runtime, "_delegated_work_owner_service", None)
        if service is not None and not is_hh_member:
            service.validate_authority(turn)

        args = call.arguments if isinstance(call.arguments, dict) else {}
        output = native_text().camera_execute(
            self, runtime, turn, args, SEND_CAMERA_PHOTO.input_schema["properties"], datetime.now(UTC), is_hh_member,
        )
        return ConversationActionReceipt(call, output)

    def _inspect_many(self, cameras, targets, vision, buf, prompt, now):
        def inspect(row):
            eid = str(row["camera_entity_id"])
            label = str(row.get("label") or row.get("area_id") or eid)
            try:
                snap, _ = self._capture_any_camera(cameras, camera_entity_id=eid)
                return self._inspect_snapshot_with_face_and_vision(
                    snap, label, vision=vision, buf=buf, prompt_q=prompt, hint=label, now=now,
                )
            except Exception as exc:
                return {"camera_entity_id": eid, "camera_label": label, "error": str(exc)[:160]}

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(targets)))) as pool:
            return list(pool.map(inspect, targets))


def _deliver_photo_to_verified_telegram(
    turn: Any, *, meta: dict[str, Any], raw_bytes: bytes, caption: str, owner_principal_id: str = ""
) -> str | None:
    token_file = os.environ.get("EVA_TELEGRAM_BOT_TOKEN_FILE", "").strip()
    if not token_file:
        return None
    try:
        from eva.adapters.connectors.telegram import TelegramBotApiAdapter
        from eva.adapters.credentials.runtime_files import read_runtime_secret_file
        from eva.adapters.credentials.telegram_bindings import load_principal_bindings

        token = read_runtime_secret_file(token_file, setting_name="EVA_TELEGRAM_BOT_TOKEN_FILE")
        bindings_file = os.environ.get("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE", "").strip()
        caller_pid = str(getattr(turn, "principal_id", "") or "").strip()
        entries = load_principal_bindings(bindings_file).bindings if bindings_file else None
        chat_id = native_text().camera_recipient(
            entries, caller_pid, owner_principal_id, os.environ.get("EVA_TELEGRAM_PROACTIVE_CHAT_ID", ""),
        )
        if not chat_id:
            return None
        ext = {"image/png": "png", "image/webp": "webp"}.get(str(meta.get("content_type") or ""), "jpg")
        fname = f"{meta.get('snapshot_id') or 'camera'}.{ext}"
        cap = f"📷 {meta.get('camera_label') or meta.get('camera_entity_id') or 'Camera'}: {caption}".strip()[:1000] if caption else None
        return TelegramBotApiAdapter(bot_token=token, timeout_seconds=10).send_photo_bytes(
            chat_id, filename=fname, raw_bytes=raw_bytes, caption=cap
        )
    except Exception:
        return None


__all__ = [
    "CameraPhotoConversationActions",
    "SEND_CAMERA_PHOTO",
]
