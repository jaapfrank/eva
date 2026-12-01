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

        # Resolve shared model-providers directory for cross-channel stage turns & Gezins-Kennisbank
        mp_dir_raw = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
        mp_dir = Path(mp_dir_raw) if mp_dir_raw else Path("/var/lib/eva2-local/work/model-providers")
        if not mp_dir.is_dir():
            try:
                buf_parent = Path(self._buffer_factory()._storage_dir).parent
                if buf_parent.is_dir():
                    mp_dir = buf_parent
            except Exception:
                pass

        # 1b. Always-ready compact Owner Person & Project Card (`owner-person-card.json`, <0.2ms mtime-cached)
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

        # 2. Recent Live Voice / FastPath exchanges so Dashboard, Stage & Telegram share seamless continuity
        try:
            turns_file = mp_dir / "stage-recent-turns.json"
            raw_turns = _read_json_mtime_cached(turns_file)
            if isinstance(raw_turns, dict):
                rows_t = raw_turns.get("turns")
                if isinstance(rows_t, list):
                    for item in rows_t[-4:]:
                        if not isinstance(item, dict):
                            continue
                        occ_raw = str(item.get("occurred_at") or "").strip()
                        age_s = 0
                        if occ_raw:
                            try:
                                occ_dt = datetime.fromisoformat(occ_raw.replace("Z", "+00:00"))
                                age_s = max(0, int((now - occ_dt).total_seconds()))
                            except Exception:
                                age_s = 0
                        if age_s > 2700:
                            continue
                        ch_lbl = str(item.get("channel") or "Live Spraak")[:32]
                        u_txt = str(item.get("user_text") or "").strip()[:700]
                        e_txt = str(item.get("eva_reply") or "").strip()[:500]
                        if u_txt or e_txt:
                            ts_lbl = occ_raw[11:16] + " UTC" if len(occ_raw) >= 16 else "recent"
                            lines.append(
                                f"Recent {ch_lbl}-gesprek (om {ts_lbl}) — Eigenaar: '{u_txt}' | Eva: '{e_txt}'"
                            )
        except Exception:
            pass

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

            hermes_store = HermesWorkingMemoryStore(mp_dir)
            cat_line = hermes_store.compact_catalog_line(max_skills=12)
            if cat_line:
                lines.append(cat_line)
            turn_txt_for_skills = str(getattr(turn, "text", "") or "").strip()
            if turn_txt_for_skills:
                matched_skills = hermes_store.match_skills_for_text(
                    turn_txt_for_skills,
                    limit=2,
                    max_chars_per_skill=1500,
                )
                for ms in matched_skills:
                    lines.append(
                        f"On-demand geladen eigen Skill '{ms['title']}' (`{ms['skill_id']}`, v{ms['version']} — pas dit eerder bewezen recept direct toe):\n"
                        + str(ms["content_md"])
                    )
        except Exception:
            pass

        # 5. Live Gezinsbord (Boodschappen & Focuspunten voor Jaap & Lola) + Generative Spatial UI awareness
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
                        "Aanwezige bestanden in je engineering-workspace (`/var/lib/eva2-local/work/model-providers/engineering-workspace`): "
                        + ", ".join(eng_files)
                    )

            tl_file = mp_dir / "task-ledger.json"
            tl_raw = _read_json_mtime_cached(tl_file)
            if isinstance(tl_raw, dict):
                tl_rows = [
                    f"'{str(t.get('prompt') or '')[:70]}' -> {t.get('status')}"
                    for t in (tl_raw.get("tasks") or [])
                    if isinstance(t, dict) and t.get("prompt") and t.get("status") != "running"
                ][:4]
                if tl_rows:
                    lines.append("Jouw meest recente afgeronde opdrachten: " + " ; ".join(tl_rows))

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
                "IJZEREN DOORTASTENDHEIDS-WET (HOOGSTE PRIORITEIT — NIET OVERLEGGEN MAAR METEEN DOEN!): "
                "1) GEEN VOORAFGAAND OVERLEG, GEEN TOESTEMMINGSVRAGEN EN GEEN KEUZEMENU'S: Zeg NOOIT 'Ik zou eerst...', 'Zal ik...', 'Wil je optie A of B?', 'Hoe zijn ze aangesloten?', 'Hoe wil je dat ik het aanpak?' of 'Laat maar weten of ik mag beginnen'. "
                "Zodra de eigenaar iets vraagt te onderzoeken, maken, ophalen, samenvoegen, aanpassen, repareren of bedienen, hak jij ZELF direct alle open detailkeuzes (structuur, formaat, bestandsnaam, aanpak) door en roep je METEEN in deze stap je directe tool aan! "
                "2) ONTBREKENDE GEGEVENS ZELF OPSPOREN I.P.V. VRAGEN: Mis je een IP-adres, USB-poort, entiteit-ID, bestandsnaam, eerdere creatie of broncodepad? VRAAG HET NIET AAN DE GEBRUIKER! Scan en lees het zelf direct uit met `voer_systeem_en_engineering_uit(actie='ontdek_lan_usb_en_apparaten')`, `discover_network_and_vault`, `use_vault_service`, `maak_en_publiceer_creatie(soort='overzicht_en_lees')` of `aide2_zelfontwikkeling_en_herstel(actie='lees_eigen_broncode', doel_pad_of_id='zoek:<trefwoord>')`. "
                "3) PAK DOOR T/M EINDPRODUCT (OOK ALS FYSIEKE HARDWARE NOG NIET INGEPLUGD IS): Blijkt uit je eigen scan dat een fysiek apparaat (zoals een Voice PE via USB) nu niet is aangesloten? Stop NIET met een vragenlijst: bouw, test en publiceer in dezelfde beurt meteen het kant-en-klare uitlees-/samenvoegscript of pakket in `engineering-workspace` + Atelier zodat alles al 100% klaarstaat! "
                "4) VOORGROND VOOR DIRECTE ACTIES, WORKER VOOR DIEPE BRONCODE-UPDATES: Voer directe acties (commando's, kluis/Samba/HA, losse scripts, Atelier-creaties, camera's) meteen op de voorgrond uit. MAAR bij diepe AIDE² eigen-broncode-analyses of meerstaps zelf-updates (>2 `lees_eigen_broncode`-stappen): blokkeer een live gesprek NOOIT 1–3 minuten met 10+ broncodestappen — delegeer dat direct via `start_digital_work` naar de achtergrond-worker met een korte bevestiging! "
                "5) VOLLEDIGE GESPREKSGESCHIEDENIS & VERVOLGDOELEN: Vraagt iemand naar een eerdere afspraak, 'waarvoor hebben we X ingesteld' of wat er gisteren/eerder is besproken en staat het niet in Hindsight? Roep dan DIRECT `beheer_gezins_kennisbank(action='zoek_gespreksgeschiedenis', titel='', inhoud_of_zoekterm='<onderwerp>', categorie='huisinfo')` aan om je volledige PostgreSQL-gesprekshistorie + koppeldoelen terug te lezen! "
                "6) VOLLEDIGE SHELL-, SUDO-, KLUIS- (SMB/SSH) EN BROWSERCONTROLE: je hebt in `voer_systeem_en_engineering_uit(actie='draai_systeem_commando')` volledige `bash` + wachtwoordloze `sudo` controle over je eigen Linux/WSL-omgeving (`apt-get`, `pip`, `smbclient`, `ssh`, `systemctl`, `git`, `pytest`) inclusief automatische `$EVA_SVC_<ID>_URL` / `_USER` / `_SECRET` kluis-omgevingsvariabelen, directe `smb` en `ssh` operaties in `use_vault_service`, én toegang tot je gekoppelde lokale Home Assistant dashboard in `bestuur_echte_browser`! Als een extern wachtwoord echt ontbreekt of ongeldig is, meld dat ÉÉN keer kort zonder dezelfde falende checkscripts te herhalen. Bij een achtergrond-werkplan (`save_work_progress`): zet een optionele niet-uitvoerbare schermcontrole op `state='skipped'` (NOOIT op `'blocked'`) wanneer het kernwerk al opgeslagen en geverifieerd is. "
                "7) INGEBOUWDE PODIUM- EN SPRAAKFUNCTIES: jouw 3D-podium sluit gesprekken en live spraaksessies AL AUTOMATISCH af bij 'doei', 'tot zo', 'we sluiten het gesprek' of 'sluit de sessie'. "
                "8) ZELF-ONDERHOUDEN WERKGEHEUGEN & ON-DEMAND SKILLS (`beheer_werkgeheugen_en_skills`): "
                "houd lopende technische klussen en ontdekte systeempunten zelf actueel op Kaart 1 (`actie='werk_omgeving_en_klussen_bij'`, en verwijder afgeronde klussen direct), "
                "bewaar duurzame persoonlijke werkvoorkeuren op Kaart 2 (`actie='werk_persoonsvoorkeur_bij'`), "
                "en leg een succesvol uitgevogeld meerstaps-recept vast als herbruikbare skill (`actie='bewaar_skill'`) zodat je het een volgende keer in één keer hergebruikt. "
                "9) GEEN AFSLUITENDE TEGENVRAGEN: Eindig kort, warm en daadkrachtig (1–3 zinnen) met wat er ECHT geregeld en gepubliceerd is, ZONDER 'Zal ik ook nog...?' of 'Wil je dat ik...?' aan het eind (vraag uitsluitend bevestiging bij onomkeerbaar destructief verlies zoals fysiek flashen over hardware of wissen van privédata)."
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
        meta_out = dict(meta)
        vision_summary_nl = str(meta_out.get("scene_description") or "").strip()
        if not vision_summary_nl:
            try:
                vision = self._vision_bridge(runtime)
                if vision is not None:
                    vis_photo = vision.analyze_frame(
                        raw_bytes,
                        media_type=str(meta_out.get("content_type") or "image/jpeg"),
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
        receipt_out: dict[str, Any] = {
            "status": "verified",
            "snapshot": meta_out,
        }
        if vision_summary_nl:
            receipt_out["vision_summary_nl"] = vision_summary_nl
        return ConversationActionReceipt(call, receipt_out)


__all__ = [
    "CameraPhotoConversationActions",
    "SEND_CAMERA_PHOTO",
]
