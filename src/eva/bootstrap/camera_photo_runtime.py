"""Foreground Owner Camera Snapshot Lookup & Outbound Photo Delivery Tool."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import os
from pathlib import Path
import re
from typing import Any, Callable

from eva.adapters.connectors.camera_snapshot_buffer import (
    CameraSnapshotRingBuffer,
    capture_live_configured_camera,
    discover_configured_cameras,
)
from eva.adapters.model.holostage_vision import HoloStageVisionBridge
from eva.application.conversation import (
    ConversationActionInputRejected,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationToolDescriptor,
)
from eva.application.holostage import HoloStageManager
from eva.application.outbound_media_claims import queue_telegram_outbound_photo

_MULTI_ALL_RE = re.compile(
    r"\b(?:alle\s+camera|allemaal|overzicht\s+van\s+(?:de\s+|alle\s+)?camera|elke\s+camera|rondje\s+langs)\b",
    re.IGNORECASE,
)
_MULTI_OTHER_RE = re.compile(
    r"\b(?:andere\s+camera|overige\s+camera|rest\s+van\s+de\s+camera|nog\s+meer\s+camera|andere\s+beelden)\b",
    re.IGNORECASE,
)

SEND_CAMERA_PHOTO = ConversationToolDescriptor(
    name="send_camera_photo",
    description=(
        "Look live through connected household cameras (Home Assistant / UniFi Protect), inspect one camera "
        "or ALL / OTHER cameras at once with vision analysis, list recent camera observations, or send a camera "
        "photo to the owner. "
        "ALWAYS call operation='inspect_camera' when the owner asks what is visible on a camera (e.g. 'Wat zie je op "
        "de camera?', 'Kijk eens bij de voordeur/tuin/oprit/keuken'). "
        "ALWAYS call operation='inspect_all_cameras' when the owner asks to check OTHER cameras ('Kun je de andere "
        "camera\\'s bekijken?', 'En de overige camera\\'s?') or ALL cameras ('Geef een overzicht van alle camera\\'s'). "
        "Use operation='send_photo' when the owner asks to send/attach a photo, and operation='list_snapshots' to list "
        "available cameras and recent camera observations."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["send_photo", "list_snapshots", "inspect_camera", "inspect_all_cameras"],
            },
            "source_mode": {
                "type": ["string", "null"],
                "enum": ["auto", "recent_event", "live", None],
            },
            "camera_entity_id": {"type": ["string", "null"], "maxLength": 120},
            "area_or_hint": {"type": ["string", "null"], "maxLength": 120},
            "snapshot_id_or_sha256": {"type": ["string", "null"], "maxLength": 80},
            "prompt": {"type": ["string", "null"], "maxLength": 280},
        },
        "required": ["operation"],
        "additionalProperties": False,
    },
    completion_guidance=(
        "Describe naturally and warmly in Dutch what you observed on each inspected camera (naming the camera clearly). "
        "If operation='send_photo' returned status='telegram_photo_queued', mention that the photo is attached. "
        "If status='unavailable', explain honestly which cameras are or aren't reachable without inventing visual details."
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

    def available_for(self, turn: Any) -> bool:
        runtime = self._runtime_loader()
        if runtime is None or getattr(turn, "project_id", None) is not None:
            return False
        if getattr(turn.audience, "kind", None) != "private_person":
            return False
        conv_id = str(getattr(turn, "conversation_id", ""))
        if conv_id.startswith("household:") or ":-" in conv_id:
            return False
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
        existing_labels = {str(c.get("label") or c.get("area_id") or "").lower() for c in cams}
        try:
            from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

            mp_dir = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
            rt_root = Path(mp_dir).parents[1] if mp_dir and len(Path(mp_dir).parents) >= 2 else Path("/var/lib/eva2-local")
            if rt_root.is_dir():
                hub = UniversalIntegrationHub(rt_root)
                for svc in hub.list_services():
                    if svc.get("service_kind") == "unifi_protect" and svc.get("has_credential"):
                        sid = str(svc["service_id"])
                        prot_res = hub.execute_service(sid, "summary", {})
                        for pc in prot_res.get("cameras") or []:
                            if not isinstance(pc, dict) or not pc.get("id"):
                                continue
                            pname = str(pc.get("name") or pc["id"])
                            if pname.lower() in existing_labels:
                                continue
                            cams.append(
                                {
                                    "camera_entity_id": f"protect:{sid}:{pc['id']}",
                                    "label": pname,
                                    "area_id": pname,
                                    "integration": "unifi_protect",
                                }
                            )
        except Exception:
            pass
        return cams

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
            rt_root = Path(mp_dir).parents[1] if mp_dir and len(Path(mp_dir).parents) >= 2 else Path("/var/lib/eva2-local")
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

        return capture_live_configured_camera(camera_entity_id=camera_entity_id, area_or_hint=area_or_hint)

    def active_context(self, turn: Any) -> tuple[Any, ...]:
        if not self.available_for(turn):
            return ()
        runtime = self._runtime_loader()
        now = datetime.now(UTC).replace(microsecond=0)
        if self._is_privacy_shield_active(runtime, now):
            return ()
        lines: list[str] = []
        try:
            recent = self._buffer_factory().list_recent(limit=6, now=now)
            for row in recent:
                desc = str(row.get("scene_description") or "").strip()
                if not desc:
                    continue
                cap_raw = str(row.get("captured_at") or "").strip()
                age_sec = 0
                if cap_raw:
                    try:
                        cap_dt = datetime.fromisoformat(cap_raw.replace("Z", "+00:00"))
                        age_sec = max(0, int((now - cap_dt).total_seconds()))
                    except Exception:
                        age_sec = 0
                if age_sec > 7200:
                    continue
                age_lbl = f"{age_sec}s" if age_sec < 120 else f"{max(1, age_sec // 60)} min"
                label = str(row.get("camera_label") or row.get("area_id") or row.get("camera_entity_id") or "camera")
                lines.append(
                    f"Eigen recente camerawaarneming van Eva op '{label}' ({row.get('camera_entity_id')}, {age_lbl} geleden): {desc}"
                )
        except Exception:
            pass
        return tuple(lines[:4])

    def conversation_instructions(self, turn: Any, available_names: tuple[str, ...]) -> tuple[str, ...]:
        if SEND_CAMERA_PHOTO.name not in available_names or not self.available_for(turn):
            return ()
        return (
            "Je hebt directe live cameratoegang via `send_camera_photo`: gebruik `operation='inspect_camera'` voor één "
            "specifieke camera, of `operation='inspect_all_cameras'` wanneer de eigenaar vraagt om 'de andere camera\\'s', "
            "'overige camera\\'s' of een overzicht van alle camera's te bekijken. Zeg nooit dat je geen camera's kunt "
            "bekijken zonder eerst `send_camera_photo` aan te roepen.",
        )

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
        service = getattr(runtime, "_delegated_work_owner_service", None)
        if service is not None:
            service.validate_authority(turn)

        args = call.arguments if isinstance(call.arguments, dict) else {}
        allowed_keys = {
            "operation",
            "source_mode",
            "camera_entity_id",
            "area_or_hint",
            "snapshot_id_or_sha256",
            "prompt",
        }
        if "operation" not in args or not set(args).issubset(allowed_keys):
            raise ConversationActionInputRejected(("operation",))
        op = args.get("operation")
        if op not in ("send_photo", "list_snapshots", "inspect_camera", "inspect_all_cameras"):
            raise ConversationActionInputRejected(("operation",))

        buf = self._buffer_factory()
        now = datetime.now(UTC)
        cam_id = str(args.get("camera_entity_id") or "").strip() or None
        hint = str(args.get("area_or_hint") or "").strip() or None
        ident = str(args.get("snapshot_id_or_sha256") or "").strip() or None
        prompt_q = (
            str(args.get("prompt") or "Beschrijf vlot en warm in het Nederlands wat of wie je ziet.").strip()[:280]
        )
        mode = str(args.get("source_mode") or "auto").strip()
        if mode not in ("auto", "recent_event", "live"):
            raise ConversationActionInputRejected(("source_mode",))

        if op == "list_snapshots":
            return ConversationActionReceipt(
                call,
                {
                    "status": "verified",
                    "recent_snapshots": buf.list_recent(
                        camera_entity_id=cam_id, area_id=hint, limit=12, now=now
                    ),
                    "available_cameras": self._discover_all_cameras(),
                },
            )

        combined_hint = f"{cam_id or ''} {hint or ''} {getattr(turn, 'text', '') or ''}".strip()
        wants_other = bool(_MULTI_OTHER_RE.search(combined_hint))
        wants_all = op == "inspect_all_cameras" or bool(_MULTI_ALL_RE.search(combined_hint)) or wants_other

        if op in ("inspect_camera", "inspect_all_cameras"):
            all_cams = self._discover_all_cameras()
            if not all_cams:
                return ConversationActionReceipt(
                    call,
                    {
                        "status": "unavailable",
                        "reason": "Er zijn momenteel geen gekoppelde camera's gevonden in Home Assistant of UniFi Protect.",
                        "available_cameras": [],
                    },
                )
            vision = self._vision_bridge(runtime)
            if vision is None:
                return ConversationActionReceipt(
                    call,
                    {
                        "status": "unavailable",
                        "reason": "De visuele beeldanalyse-brug is momenteel niet beschikbaar.",
                        "available_cameras": all_cams,
                    },
                )

            if wants_all:
                targets = list(all_cams)
                excluded_cam = ""
                if wants_other and len(all_cams) > 1:
                    recent_rows = buf.list_recent(limit=3, now=now)
                    if recent_rows:
                        last_eid = str(recent_rows[0].get("camera_entity_id") or "")
                        last_lbl = str(recent_rows[0].get("camera_label") or "").lower()
                        filtered = [
                            c
                            for c in all_cams
                            if str(c.get("camera_entity_id")) != last_eid
                            and str(c.get("label") or "").lower() != last_lbl
                        ]
                        if filtered:
                            excluded_cam = last_eid
                            targets = filtered
                elif wants_other and len(all_cams) == 1:
                    only = all_cams[0]
                    return ConversationActionReceipt(
                        call,
                        {
                            "status": "verified",
                            "inspected_count": 0,
                            "note_nl": (
                                f"Er is op dit moment slechts één camera gekoppeld ({only.get('label') or only.get('camera_entity_id')}); "
                                "er zijn geen andere camera's zichtbaar in Home Assistant of UniFi Protect."
                            ),
                            "available_cameras": all_cams,
                        },
                    )
                targets = targets[:5]
            else:
                try:
                    snap_single, area_lbl = self._capture_any_camera(
                        all_cams, camera_entity_id=cam_id, area_or_hint=hint
                    )
                    vis_rec = vision.analyze_frame(
                        snap_single.data, media_type=snap_single.content_type, focus_hint=prompt_q
                    )
                    meta_s = buf.record_snapshot(
                        snap_single,
                        area_id=area_lbl,
                        camera_label=area_lbl,
                        scene_description=vis_rec.summary_nl,
                        source_kind="live_owner_inspect",
                        now=now,
                    )
                    return ConversationActionReceipt(
                        call,
                        {
                            "status": "verified",
                            "inspected_count": 1,
                            "observations": [
                                {
                                    "camera_entity_id": snap_single.entity_id,
                                    "camera_label": area_lbl,
                                    "summary_nl": vis_rec.summary_nl,
                                    "captured_at": meta_s["captured_at"],
                                }
                            ],
                            "available_cameras": all_cams,
                        },
                    )
                except Exception as exc:
                    return ConversationActionReceipt(
                        call,
                        {
                            "status": "unavailable",
                            "reason": f"Kon gevraagde camera niet uitlezen ({exc}).",
                            "available_cameras": all_cams,
                        },
                    )

            def _inspect_one(cam_row: dict[str, Any]) -> dict[str, Any]:
                eid = str(cam_row["camera_entity_id"])
                lbl = str(cam_row.get("label") or cam_row.get("area_id") or eid)
                try:
                    snap_i, _ = self._capture_any_camera(all_cams, camera_entity_id=eid)
                    vr = vision.analyze_frame(snap_i.data, media_type=snap_i.content_type, focus_hint=prompt_q)
                    meta_i = buf.record_snapshot(
                        snap_i,
                        area_id=lbl,
                        camera_label=lbl,
                        scene_description=vr.summary_nl,
                        source_kind="live_owner_inspect",
                        now=now,
                    )
                    return {
                        "camera_entity_id": eid,
                        "camera_label": lbl,
                        "summary_nl": vr.summary_nl,
                        "captured_at": meta_i["captured_at"],
                    }
                except Exception as exc_i:
                    return {
                        "camera_entity_id": eid,
                        "camera_label": lbl,
                        "error": str(exc_i)[:160],
                    }

            with ThreadPoolExecutor(max_workers=min(4, max(1, len(targets)))) as pool:
                obs_list = list(pool.map(_inspect_one, targets))
            return ConversationActionReceipt(
                call,
                {
                    "status": "verified",
                    "inspected_count": sum(1 for x in obs_list if x.get("summary_nl")),
                    "excluded_previous_camera": excluded_cam or None,
                    "observations": obs_list,
                    "available_cameras": all_cams,
                },
            )

        resolved: tuple[dict[str, Any], bytes] | None = None
        if mode in ("recent_event", "auto"):
            candidate = buf.get_snapshot(
                ident, camera_entity_id=cam_id, area_id=hint, now=now
            )
            if candidate is not None:
                if mode == "recent_event" or ident:
                    resolved = candidate
                else:
                    try:
                        cap_dt = datetime.fromisoformat(
                            str(candidate[0]["captured_at"]).replace("Z", "+00:00")
                        )
                        if (now - cap_dt).total_seconds() <= 3 * 3600:
                            resolved = candidate
                    except Exception:
                        resolved = candidate

        if resolved is None and mode in ("live", "auto"):
            try:
                snap, target_area = capture_live_configured_camera(
                    camera_entity_id=cam_id, area_or_hint=hint
                )
                meta = buf.record_snapshot(
                    snap,
                    area_id=target_area,
                    source_kind="live_owner_request",
                    now=now,
                )
                resolved = (meta, snap.data)
            except Exception as exc:
                if mode == "live":
                    return ConversationActionReceipt(
                        call,
                        {
                            "status": "unavailable",
                            "reason": f"Live camera snapshot mislukt ({type(exc).__name__})",
                        },
                    )

        if resolved is None and mode == "auto":
            resolved = buf.get_snapshot(
                ident, camera_entity_id=cam_id, area_id=hint, now=now
            )

        if resolved is None:
            return ConversationActionReceipt(
                call,
                {
                    "status": "unavailable",
                    "reason": "Er staat nog geen passende camerafoto in de buffer en er kon geen live snapshot worden opgehaald.",
                    "available_cameras": discover_configured_cameras(),
                },
            )

        meta, raw_bytes = resolved
        conv_id = str(getattr(turn, "conversation_id", ""))
        msg_id = str(getattr(turn, "message_id", ""))
        if conv_id.startswith("telegram:"):
            queue_telegram_outbound_photo(msg_id, meta=meta, raw_bytes=raw_bytes)
            return ConversationActionReceipt(
                call,
                {
                    "status": "telegram_photo_queued",
                    "snapshot": meta,
                },
            )
        return ConversationActionReceipt(
            call,
            {
                "status": "verified",
                "snapshot": meta,
            },
        )


__all__ = [
    "CameraPhotoConversationActions",
    "SEND_CAMERA_PHOTO",
]
