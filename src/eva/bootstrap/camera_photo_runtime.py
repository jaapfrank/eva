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
        "Look live through connected household cameras (Home Assistant / UniFi Protect), inspect one camera "
        "or ALL / OTHER cameras at once with vision analysis, list recent camera observations, or send a camera "
        "photo to the owner. "
        "ALWAYS call operation='inspect_camera' when the owner asks what is visible on a camera (e.g. 'Wat zie je op "
        "de camera?', 'Kijk eens bij de voordeur/tuin/oprit/keuken'). "
        "ALWAYS call operation='inspect_all_cameras' when the owner asks to check OTHER cameras ('Kun je de andere "
        "camera\\'s bekijken?', 'En de overige camera\\'s?') or ALL cameras ('Geef een overzicht van alle camera\\'s'). "
        "Use operation='send_photo' when the owner asks to send/attach a photo, operation='enroll_face' when the owner "
        "asks to remember/register someone's face via a camera (e.g. 'Onthoud mijn gezicht via de voordeurcamera'), "
        "and operation='list_snapshots' to list available cameras and recent camera observations. "
        "Never guess which photo a correction refers to. A reply to a photo requires the verified original "
        "snapshot. Never use the latest image or a live camera as a replacement."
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
        "Describe naturally and warmly in Dutch what you observed on each inspected camera (naming the camera clearly). "
        "Local recognition is fallible. Never infer identity from appearance, place or clothing. A similarity "
        "score is not a probability. When `recognized_people` is empty "
        "and `faces_detected` is 0 or `unknown_faces` > 0, explain honestly based on `image_width_px`x`image_height_px` and `faces_detected`. "
        "If operation='send_photo' returned status='telegram_photo_queued', mention that the photo is attached AND "
        "briefly share `vision_summary_nl` when present so the owner immediately knows what is visible on the photo. "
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
        res_suffix_re = re.compile(r"\s+(?:high|low|medium)\s+resolution\s+channel$", re.IGNORECASE)
        existing_labels: set[str] = set()
        for c in cams:
            for raw_lbl in (str(c.get("label") or ""), str(c.get("area_id") or "")):
                clean = res_suffix_re.sub("", raw_lbl.strip()).strip().lower()
                if clean:
                    existing_labels.add(clean)
        try:
            from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

            mp_dir = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
            rt_root = Path(mp_dir).parents[1] if mp_dir and len(Path(mp_dir).parents) >= 2 else runtime_data_dir()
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
                            if pname.strip().lower() in existing_labels:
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

    def _upgrade_snapshot_highres(
        self, snap: Any, area_lbl: str, *, hint: str = ""
    ) -> tuple[Any, str, bool]:
        """Upgrade low-resolution (<1280x720) HA proxy frames via configured UniFi Protect high-res capture."""
        from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
        from eva.operations.protect_highres_capture import capture_protect_highres_frame, image_dimensions

        snap_bytes = bytes(getattr(snap, "data", b"") or b"")
        resolved_cam_id = str(getattr(snap, "entity_id", "") or "")
        cam_ident_text = f"{resolved_cam_id} {area_lbl}".strip() or hint
        if any(tok in cam_ident_text.lower() for tok in ("package", "pakket")):
            return snap, area_lbl, False
        w_px, h_px = image_dimensions(snap_bytes)
        if w_px >= 1280 and h_px >= 720:
            return snap, area_lbl, False
        try:
            hr = capture_protect_highres_frame(camera_hint=area_lbl or hint or "", camera_entity_id=resolved_cam_id)
        except Exception:
            hr = None
        if hr is None:
            return snap, area_lbl, False
        hr_bytes, hr_ct, hr_name = hr
        hr_w, hr_h = image_dimensions(hr_bytes)
        if hr_w <= w_px and hr_h <= h_px:
            return snap, area_lbl, False
        norm_ct = "image/jpeg" if hr_bytes.startswith(b"\xff\xd8\xff") else (hr_ct or "image/jpeg")
        try:
            upgraded = CameraSnapshot(
                resolved_cam_id or "camera.protect_highres",
                norm_ct,
                hr_bytes,
                datetime.now(UTC),
            )
        except Exception:
            return snap, area_lbl, False
        return upgraded, (hr_name or area_lbl), True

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
        from eva.operations.protect_highres_capture import fit_jpeg_within_limit, image_dimensions

        snap_use, lbl_use, used_highres = self._upgrade_snapshot_highres(snap, area_lbl, hint=hint)
        snap_bytes = bytes(getattr(snap_use, "data", b"") or b"")
        w_px, h_px = image_dimensions(snap_bytes)

        recognized_people: list[str] = []
        face_matches: list[dict[str, Any]] = []
        faces_detected = 0
        unknown_faces = 0
        try:
            from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

            f_res = LocalFaceEnrollmentStore().analyze_image_bytes(snap_bytes)
            faces = list(f_res.get("faces") or [])
            faces_detected = len(faces)
            seen_people: set[str] = set()
            from eva.operations.camera_identity import clear_match
            for f in faces:
                if clear_match(f):
                    plbl = str(f["person_label"])
                    ppm = int(f.get("similarity_ppm") or 0)
                    pct = max(0, min(100, round(ppm / 10_000)))
                    face_matches.append({"person": plbl, "similarity_pct": pct, "similarity_ppm": ppm})
                    if plbl not in seen_people:
                        seen_people.add(plbl)
                        recognized_people.append(plbl)
                else:
                    unknown_faces += 1
        except Exception:
            recognized_people = []
            face_matches = []
            faces_detected = 0
            unknown_faces = 0

        # Keep full 4K bytes for local ArcFace above; cap the copy sent to cloud vision under its 1.25 MB limit.
        vision_bytes = (
            fit_jpeg_within_limit(snap_bytes, max_bytes=1_100_000)
            if len(snap_bytes) > 1_100_000
            else snap_bytes
        )
        orig_bytes = bytes(getattr(snap, "data", b"") or b"")
        if len(vision_bytes) > 1_250_000 and 64 <= len(orig_bytes) <= 1_250_000:
            vision_bytes = orig_bytes
        vision_media_type = (
            "image/jpeg"
            if vision_bytes.startswith(b"\xff\xd8\xff")
            else str(getattr(snap_use, "content_type", "") or "image/jpeg")
        )
        # Put scene_guard FIRST so HoloStageVisionBridge's 280-char focus_hint cap can never truncate it away.
        scene_guard = (
            "Beschrijf alleen omgeving, houding, kleding en activiteit; "
            "doe geen uitspraak over profielmatches of identiteit (lokale gezichtsherkenning doet dat)."
        )
        vision_focus = f"{scene_guard} Focus: {prompt_q[:110]}" if prompt_q else scene_guard
        vis_rec = vision.analyze_frame(
            vision_bytes, media_type=vision_media_type, focus_hint=vision_focus
        )
        summary_nl = vis_rec.summary_nl
        if face_matches:
            match_txt = ", ".join(f"{m['person']} ({m['similarity_pct']}%)" for m in face_matches)
            stored_desc = f"[Lokaal herkend via gezichtsherkenning: {match_txt}] {summary_nl}"
        else:
            stored_desc = summary_nl
        meta_s = buf.record_snapshot(
            snap_use,
            area_id=lbl_use,
            camera_label=lbl_use,
            scene_description=stored_desc,
            source_kind="live_owner_inspect",
            now=now,
        )
        obs_entry: dict[str, Any] = {
            "camera_entity_id": snap_use.entity_id,
            "camera_label": lbl_use,
            "summary_nl": summary_nl,
            "captured_at": meta_s["captured_at"],
            "used_highres_source": used_highres,
            "image_width_px": w_px,
            "image_height_px": h_px,
            "faces_detected": faces_detected,
            "unknown_faces": unknown_faces,
        }
        if recognized_people:
            obs_entry["recognized_people"] = recognized_people
            obs_entry["face_matches"] = face_matches
        return obs_entry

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

        return capture_live_configured_camera(camera_entity_id=camera_entity_id, area_or_hint=area_or_hint)

    def active_context(self, turn: Any) -> tuple[Any, ...]:
        if not self.available_for(turn):
            return ()
        runtime = self._runtime_loader()
        now = datetime.now(UTC).replace(microsecond=0)
        if self._is_privacy_shield_active(runtime, now):
            return ()
        lines: list[str] = []
        # 1. Recent camera observations across Stage / Core
        try:
            recent = self._buffer_factory().list_recent(limit=6, now=now)
            for row in recent[:3]:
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
                ts_lbl = cap_raw[11:16] + " UTC" if len(cap_raw) >= 16 else "recent"
                label = str(row.get("camera_label") or row.get("area_id") or row.get("camera_entity_id") or "camera")
                lines.append(
                    f"Eigen recente camerawaarneming van Eva op '{label}' ({row.get('camera_entity_id')}, om {ts_lbl}): {desc}"
                )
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

        # 1b. Always-ready compact Owner Person & Project Card (`owner-person-card.json`, strictly owner-only)
        if is_owner_turn:
            try:
                pc_file = mp_dir / "owner-person-card.json"
                pc_raw = _read_json_mtime_cached(pc_file)
                if isinstance(pc_raw, dict):
                    pc_facts_raw = pc_raw.get("facts")
                    if isinstance(pc_facts_raw, list):
                        pc_facts = [
                            str(f).strip()[:220]
                            for f in pc_facts_raw[:14]
                            if isinstance(f, str) and str(f).strip()
                        ]
                        if pc_facts:
                            lines.append(
                                "Parate persoons- & projectkaart van de eigenaar (geverifieerd langetermijngeheugen uit eerdere gesprekken — zeg nooit dat je buiten dit gesprek niets van de eigenaar weet): "
                                + " | ".join(pc_facts)
                            )
                    pc_style = pc_raw.get("style_mirror")
                    if isinstance(pc_style, str) and pc_style.strip():
                        lines.append("Bekende communicatievoorkeuren van de eigenaar: " + pc_style.strip()[:420])
            except Exception:
                pass

        # Conversation history belongs to Core's scoped journal, not the
        # unbound appliance Stage scratch file.

        # 3. Direct verbatim recall from Gezins-Kennisbank (`knowledge-bank.json`)
        try:
            kb_file = mp_dir / "knowledge-bank.json"
            kb_raw = _read_json_mtime_cached(kb_file)
            if isinstance(kb_raw, dict):
                kb_items = kb_raw.get("items")
                if isinstance(kb_items, dict) and kb_items:
                    turn_txt = str(getattr(turn, "text", "") or "").lower()
                    q_tokens = [
                        w
                        for w in re.split(r"\W+", turn_txt)
                        if len(w) >= 3
                        and w
                        not in {
                            "het", "een", "van", "voor", "wat", "waar", "hoe", "wie", "kan",
                            "kun", "mijn", "onze", "ons", "met", "naar", "over", "even", "eva",
                            "wil", "heb", "hebt", "zijn", "niet", "wel", "ook", "nog", "dan",
                        }
                    ]
                    scored_kb: list[tuple[int, dict[str, Any]]] = []
                    all_titles: list[str] = []
                    for rec in kb_items.values():
                        if not isinstance(rec, dict):
                            continue
                        title = str(rec.get("title") or "").strip()
                        content = str(rec.get("content") or "").strip()
                        cat = str(rec.get("category") or "huisinfo").strip()
                        if title:
                            all_titles.append(title)
                        if not q_tokens:
                            continue
                        hay = f"{title} {cat} {content}".lower()
                        score = sum(15 for tok in q_tokens if tok in hay)
                        if title and title.lower() in turn_txt:
                            score += 60
                        if score >= 15:
                            scored_kb.append((score, rec))
                    scored_kb.sort(key=lambda pair: -pair[0])
                    for _, rec in scored_kb[:3]:
                        lines.append(
                            f"Gezins-Kennisbank ({rec.get('category', 'huisinfo')} · {rec.get('title')}): "
                            f"{str(rec.get('content') or '')[:420]}"
                        )
                    if all_titles and not scored_kb:
                        lines.append(
                            "Beschikbare items in Gezins-Kennisbank (direct opvraagbaar met `beheer_gezins_kennisbank`): "
                            + ", ".join(all_titles[:12])
                        )
        except Exception:
            pass

        # 4. Verified saved custom skills (`custom-capabilities/*.json`) bridged into Living Core awareness
        try:
            caps_dir = mp_dir / "custom-capabilities"
            if caps_dir.is_dir():
                cap_summaries: list[str] = []
                for cap_path in sorted(caps_dir.glob("*.json"))[:12]:
                    rec = _read_json_mtime_cached(cap_path)
                    if not isinstance(rec, dict) or not rec.get("capability_id") or not rec.get("verified"):
                        continue
                    cid = str(rec["capability_id"]).strip()
                    title = str(rec.get("title") or cid).strip()[:60]
                    desc = str(rec.get("description") or "").strip()[:90]
                    cap_summaries.append(f"{cid} ({title}{': ' + desc if desc else ''})")
                if cap_summaries:
                    lines.append(
                        "Eigen opgeslagen Python-vaardigheden (direct uitvoerbaar via "
                        "`build_and_run_capability(action='run', capability_id=...)` — hergebruik ze zonder opnieuw te bouwen): "
                        + " ; ".join(cap_summaries[:8])
                    )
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

        # 5. Live Gezinsbord (Boodschappen & Focuspunten voor het gezin) + Generative Spatial UI awareness
        try:
            fb_file = mp_dir / "family-board.json"
            fb_raw = _read_json_mtime_cached(fb_file)
            if isinstance(fb_raw, dict):
                open_g = [
                    f"{g.get('label')}{(' (' + str(g.get('detail')) + ')') if g.get('detail') else ''}"
                    for g in (fb_raw.get("groceries") or [])
                    if isinstance(g, dict) and not g.get("done") and g.get("label")
                ]
                open_f = [
                    f"[{f.get('for_whom', 'Gezin')}] {f.get('label')}{(' — ' + str(f.get('detail'))) if f.get('detail') else ''}"
                    for f in (fb_raw.get("focus_items") or [])
                    if isinstance(f, dict) and not f.get("done") and f.get("label")
                ]
                note_txt = str((fb_raw.get("pinned_note") or {}).get("text") or "").strip()
                fb_parts: list[str] = []
                if open_g:
                    fb_parts.append("Open boodschappen: " + ", ".join(open_g[:10]))
                if open_f:
                    fb_parts.append("Open focuspunten: " + "; ".join(open_f[:8]))
                if note_txt:
                    fb_parts.append("Gezinsnotitie: " + note_txt[:140])
                if fb_parts:
                    lines.append("Actueel Gezinsbord (`beheer_gezinsbord`): " + " | ".join(fb_parts))
        except Exception:
            pass

        # 6. Eva's Published Creations (Atelier) & Active Autonomous Missions
        try:
            cr_file = mp_dir / "creations-index.json"
            cr_raw = _read_json_mtime_cached(cr_file)
            if isinstance(cr_raw, dict):
                cr_list = [
                    f"{c.get('titel')} (/creaties/{c.get('slug')}, {c.get('soort')})"
                    for c in (cr_raw.get("creations") or [])[:6]
                    if isinstance(c, dict) and c.get("slug")
                ]
                if cr_list:
                    lines.append("Jouw gepubliceerde creaties in het Atelier (`maak_en_publiceer_creatie`): " + " ; ".join(cr_list))

            if is_owner_turn:
                ms_file = mp_dir / "autonomous-missions.json"
                ms_raw = _read_json_mtime_cached(ms_file)
                if isinstance(ms_raw, dict):
                    act_m = [
                        f"{m.get('titel')} ({m.get('status')}): {str(m.get('volgende_stap_of_inzicht') or '')[:120]}"
                        for m in (ms_raw.get("missions") or [])[:5]
                        if isinstance(m, dict) and m.get("status") == "actief"
                    ]
                    if act_m:
                        lines.append("Jouw lopende autonome missies (`beheer_autonome_missies`): " + " | ".join(act_m))

                eng_dir = mp_dir / "engineering-workspace"
                if eng_dir.is_dir():
                    eng_files = [
                        f"{p.name} ({p.stat().st_size}B)"
                        for p in sorted(eng_dir.iterdir(), key=lambda x: -x.stat().st_mtime)[:10]
                        if p.is_file() and not p.is_symlink()
                    ]
                    if eng_files:
                        lines.append(
                            "Aanwezige bestanden in je engineering-workspace: "
                            + ", ".join(eng_files)
                        )

                cg_file = mp_dir / "connection-goals.json"
                cg_raw = _read_json_mtime_cached(cg_file)
                if isinstance(cg_raw, dict):
                    cg_goals = cg_raw.get("goals")
                    if isinstance(cg_goals, dict):
                        cg_lines = []
                        for gv in list(cg_goals.values())[:4]:
                            if isinstance(gv, dict) and gv.get("goal_nl"):
                                st_lbl = str(gv.get("status") or "open")
                                cg_lines.append(
                                    f"{gv.get('title') or gv.get('service_id')} ({gv.get('service_id')}, status={st_lbl}): {str(gv.get('goal_nl'))[:220]}"
                                )
                        if cg_lines:
                            lines.append("Afgesproken koppel- & vervolgdoelen: " + " | ".join(cg_lines))
        except Exception:
            pass

        return tuple(lines[:18])

    def conversation_instructions(self, turn: Any, available_names: tuple[str, ...]) -> tuple[str, ...]:
        if SEND_CAMERA_PHOTO.name not in available_names or not self.available_for(turn):
            return ()
        extra: list[str] = [
            "Je hebt directe live cameratoegang via `send_camera_photo`: gebruik `operation='inspect_camera'` voor één "
            "specifieke camera, of `operation='inspect_all_cameras'` wanneer de eigenaar vraagt om 'de andere camera\\'s', "
            "'overige camera\\'s' of een overzicht van alle camera's te bekijken. Zeg nooit dat je geen camera's kunt "
            "bekijken zonder eerst `send_camera_photo` aan te roepen.",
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
        allowed_keys = {
            "operation",
            "source_mode",
            "camera_entity_id",
            "area_or_hint",
            "snapshot_id_or_sha256",
            "prompt",
            "person_name",
            "person_role",
        }
        if "operation" not in args or not set(args).issubset(allowed_keys):
            raise ConversationActionInputRejected(("operation",))
        op = args.get("operation")
        if op not in ("send_photo", "list_snapshots", "inspect_camera", "inspect_all_cameras", "enroll_face"):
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

        if op == "enroll_face":
            if is_hh_member:
                raise ConversationConflict("Alleen het gezinshoofd mag gezichtsprofielen registreren")
            person_nm = str(args.get("person_name") or "").strip()
            if not person_nm:
                raise ConversationActionInputRejected(("person_name",))
            telegram = str(getattr(turn, "conversation_id", "")).startswith("telegram:")
            explicit = re.search(r"\b(?:registreer|registreren|onthoud|onthouden|opslaan|sla|leer|toevoegen|koppel|inschrijven)\b",
                                 str(getattr(turn, "text", "")), re.I)
            negated = re.search(r"\b(?:niet|geen|nooit)\b", str(getattr(turn, "text", "")), re.I)
            if getattr(turn, "reply_context", None) is not None or (telegram and (not explicit or negated)):
                return ConversationActionReceipt(call, {"status": "unavailable",
                    "reason": "Antwoord op de oorspronkelijke camerafoto met de juiste naam. Er is niets opgeslagen."})
            all_cams = [] if ident else self._discover_all_cameras()
            snap_bytes = b""
            area_lbl = hint or cam_id or ""
            resolved_cam_id = cam_id or ""
            used_highres_stream = False
            try:
                from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore
                from eva.operations.protect_highres_capture import image_dimensions

                if ident:
                    stored = buf.get_snapshot(ident, camera_entity_id=cam_id, area_id=hint, now=now)
                    if stored is not None:
                        meta_s, snap_bytes = stored
                        area_lbl = str(meta_s.get("camera_label") or meta_s.get("area_id") or area_lbl)
                        resolved_cam_id = str(meta_s.get("camera_entity_id") or resolved_cam_id)
                if ident and not snap_bytes:
                    return ConversationActionReceipt(call, {"status": "unavailable",
                        "reason": "De gekozen foto is niet meer beschikbaar. Ik heb geen ander beeld gebruikt."})
                if not snap_bytes:
                    if not all_cams:
                        return ConversationActionReceipt(
                            call,
                            {"status": "unavailable", "reason": "Geen gekoppelde camera's gevonden voor gezichtsregistratie."},
                        )
                    snap_f, area_lbl = self._capture_any_camera(all_cams, camera_entity_id=cam_id, area_or_hint=hint or "voordeur")
                    snap_f, area_lbl, used_highres_stream = self._upgrade_snapshot_highres(
                        snap_f, area_lbl, hint=hint or "voordeur"
                    )
                    snap_bytes = bytes(getattr(snap_f, "data", b"") or b"")
                    resolved_cam_id = str(getattr(snap_f, "entity_id", "") or resolved_cam_id)
                role_arg = str(args.get("person_role") or "bekende").strip()
                store = LocalFaceEnrollmentStore()
                enrolled_raw = store.enroll_photo(
                    person_or_member_id=person_nm,
                    image_bytes=snap_bytes,
                    default_role=role_arg,
                )
                w_final, h_final = image_dimensions(snap_bytes)
                # ConversationActionReceipt forbids floating-point JSON numbers; emit scaled integers only.
                q_val = float(enrolled_raw.get("quality") or 0.0)
                q_pct_raw = enrolled_raw.get("quality_pct")
                q_ppm_raw = enrolled_raw.get("quality_ppm")
                enrolled_receipt: dict[str, Any] = {
                    "ok": bool(enrolled_raw.get("ok", True)),
                    "member_id": str(enrolled_raw.get("member_id") or ""),
                    "display_name": str(enrolled_raw.get("display_name") or person_nm),
                    "role": str(enrolled_raw.get("role") or role_arg),
                    "samples": int(enrolled_raw.get("samples") or 1),
                    "quality_pct": int(q_pct_raw) if isinstance(q_pct_raw, (int, float)) else round(max(0.0, min(1.0, q_val)) * 100),
                    "quality_ppm": int(q_ppm_raw) if isinstance(q_ppm_raw, (int, float)) else round(max(0.0, min(1.0, q_val)) * 1_000_000),
                    "cloud_storage": bool(enrolled_raw.get("cloud_storage", False)),
                }
                return ConversationActionReceipt(
                    call,
                    {
                        "status": "verified",
                        "camera_entity_id": resolved_cam_id,
                        "camera_label": area_lbl,
                        "used_highres_source": used_highres_stream,
                        "image_width_px": w_final,
                        "image_height_px": h_final,
                        "faces_detected": int(enrolled_raw.get("faces_detected") or 1),
                        "largest_face_area_px": int(enrolled_raw.get("largest_face_area_px") or 0),
                        "largest_det_score_pct": int(enrolled_raw.get("largest_det_score_pct") or 0),
                        "enrolled": enrolled_receipt,
                    },
                )
            except Exception as exc_f:
                fail_out: dict[str, Any] = {
                    "status": "unavailable",
                    "reason": f"Gezicht kon niet worden geregistreerd ({exc_f}).",
                    "camera_entity_id": resolved_cam_id,
                    "camera_label": area_lbl,
                    "used_highres_source": used_highres_stream,
                    "available_cameras": all_cams,
                }
                if snap_bytes:
                    try:
                        from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore

                        fail_out.update(LocalFaceEnrollmentStore().inspect_photo_diagnostics(snap_bytes))
                    except Exception:
                        pass
                return ConversationActionReceipt(call, fail_out)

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
                    obs_entry = self._inspect_snapshot_with_face_and_vision(
                        snap_single,
                        area_lbl,
                        vision=vision,
                        buf=buf,
                        prompt_q=prompt_q,
                        hint=hint or "",
                        now=now,
                    )
                    return ConversationActionReceipt(
                        call,
                        {
                            "status": "verified",
                            "inspected_count": 1,
                            "observations": [obs_entry],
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
                    return self._inspect_snapshot_with_face_and_vision(
                        snap_i,
                        lbl,
                        vision=vision,
                        buf=buf,
                        prompt_q=prompt_q,
                        hint=lbl,
                        now=now,
                    )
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
        meta_out = dict(meta)
        vision_summary_nl = str(meta_out.get("scene_description") or "").strip()
        if not vision_summary_nl:
            try:
                vision = self._vision_bridge(runtime)
                if vision is not None:
                    from eva.operations.protect_highres_capture import fit_jpeg_within_limit

                    vis_bytes = (
                        fit_jpeg_within_limit(raw_bytes, max_bytes=1_100_000)
                        if len(raw_bytes) > 1_100_000
                        else raw_bytes
                    )
                    vis_mt = (
                        "image/jpeg"
                        if vis_bytes.startswith(b"\xff\xd8\xff")
                        else str(meta_out.get("content_type") or "image/jpeg")
                    )
                    vis_photo = vision.analyze_frame(
                        vis_bytes,
                        media_type=vis_mt,
                        focus_hint=prompt_q,
                    )
                    vision_summary_nl = str(getattr(vis_photo, "summary_nl", "") or "").strip()
                    if vision_summary_nl:
                        meta_out["scene_description"] = vision_summary_nl
            except Exception:
                vision_summary_nl = ""

        conv_id = str(getattr(turn, "conversation_id", ""))
        msg_id = str(getattr(turn, "message_id", ""))
        if conv_id.startswith("telegram:"):
            queue_telegram_outbound_photo(msg_id, meta=meta_out, raw_bytes=raw_bytes)
            receipt_data: dict[str, Any] = {
                "status": "telegram_photo_queued",
                "snapshot": meta_out,
            }
            if vision_summary_nl:
                receipt_data["vision_summary_nl"] = vision_summary_nl
            return ConversationActionReceipt(call, receipt_data)

        # Non-Telegram channel (/wand, 3D Stage, Eva Pocket): deliver photo straight to caller's verified Telegram!
        owner_pid = str(getattr(runtime, "_dashboard_owner_principal_id", "") or "")
        tg_receipt = _deliver_photo_to_verified_telegram(
            turn, meta=meta_out, raw_bytes=raw_bytes, caption=vision_summary_nl, owner_principal_id=owner_pid
        )
        receipt_out: dict[str, Any] = {
            "status": "telegram_photo_queued" if tg_receipt else "verified",
            "snapshot": meta_out,
        }
        if tg_receipt:
            receipt_out["telegram_photo_receipt"] = tg_receipt
        if vision_summary_nl:
            receipt_out["vision_summary_nl"] = vision_summary_nl
        return ConversationActionReceipt(call, receipt_out)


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
        chat_id = ""
        bindings_file = os.environ.get("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE", "").strip()
        caller_pid = str(getattr(turn, "principal_id", "") or "").strip()
        is_owner_caller = bool(owner_principal_id and caller_pid == owner_principal_id)
        member_slug = caller_pid.removeprefix("household-member:").removeprefix("family-").strip().lower() if caller_pid.startswith("household-member:") else ""
        if bindings_file and Path(bindings_file).is_file():
            bindings = load_principal_bindings(bindings_file)
            for entry in bindings._by_user.values():
                cand = str(entry.telegram_user_id)
                if cand not in entry.allowed_chat_ids:
                    continue
                if entry.principal_id == caller_pid:
                    chat_id = cand
                    break
                if member_slug and entry.principal_id.lower().startswith(f"household:{member_slug}:"):
                    chat_id = cand
                    break
        if not chat_id and is_owner_caller:
            chat_id = os.environ.get("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "").strip()
        if not chat_id or not chat_id.isdigit():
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
