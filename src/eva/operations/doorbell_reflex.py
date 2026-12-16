"""Autonomous Doorbell, Visitor & Courier Shed Reflex Daemon (#191)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from eva.adapters.connectors.camera_snapshot_buffer import (
    CameraSnapshotRingBuffer,
    capture_live_configured_camera,
)
from eva.adapters.model.holostage_vision import HoloStageVisionBridge
from eva.application.biometric_presence import BiometricPresenceFusion
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.data_paths import model_provider_dir
from eva.operations.appliance_fastpath import ha_invoke_service, ha_list_all_states
from eva.operations.appliance_realtime_voice import synthesize_neural_dutch_mp3
from eva.operations.doorbell_tts_ring import (
    append_wall_proactive_alert as _append_wall_proactive_alert,
    detect_lan_ipv4 as _detect_lan_ipv4,
    notify_household_telegram,
    read_doorbell_tts_clip,
    stage_doorbell_tts_clip,
)
from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore
from eva.operations.camera_frames import PERSON_OFFSETS, capture_person
from eva.operations.doorbell_evidence import (
    DoorScene, RingObservation, VISION_CHECK, current, door_trigger, fresh_transition, package_readings, visual_evidence,
)
from eva.operations.unknown_face_ledger import (
    UnknownFaceLedger,
    clean_camera_label,
    split_unknown_embeddings,
    unknown_scene_marker,
    who_is_this_text,
)

_DOORBELL_RING_COOLDOWN_S = 12.0
_PACKAGE_DETECT_COOLDOWN_S = 15.0
_PERSON_DETECT_COOLDOWN_S = 90.0
_CAMERA_PERSON_COOLDOWN_S = 60.0
_RESIDENT_WELCOME_COOLDOWN_S = 900.0


class DoorbellReflexController:
    """Decision & actuator engine for doorbell rings, resident arrivals, visitors, and couriers."""

    def __init__(
        self,
        *,
        ha_url: str,
        ha_token: str,
        mp_dir: Path | None = None,
        face_store: LocalFaceEnrollmentStore | None = None,
        biometrics: BiometricPresenceFusion | None = None,
        telegram_bot_token: str | None = None,
        tts_synthesizer: Callable[[str], tuple[bytes, str] | None] | None = None,
        snapshot_capturer: Callable[..., tuple[Any, str]] | None = None,
        highres_capturer: Callable[..., tuple[bytes, str, str] | None] | None = None,
        vision_analyzer: Callable[[bytes], str] | None = None,
        wizard_port: int = 8765,
    ) -> None:
        self.ha_url = ha_url.strip().rstrip("/")
        self.ha_token = ha_token.strip()
        self.mp_dir = Path(mp_dir) if mp_dir is not None else model_provider_dir()
        self.hh = HouseholdHeadSettings(self.mp_dir)
        self.face_store = face_store or LocalFaceEnrollmentStore(self.mp_dir, household_settings=self.hh)
        self.biometrics = biometrics or BiometricPresenceFusion(self.mp_dir, self.hh)
        self.unknown_faces = UnknownFaceLedger(self.mp_dir)
        self.telegram_bot_token = (telegram_bot_token or "").strip()
        self._tts_synth = tts_synthesizer or (lambda txt: synthesize_neural_dutch_mp3(txt, language="nl-NL"))
        self._capture_snapshot = snapshot_capturer or capture_live_configured_camera
        self._capture_highres = highres_capturer
        self._vision_analyzer = vision_analyzer
        self._ring_observation = RingObservation()
        self.wizard_port = wizard_port

        self._lock = threading.Lock()
        self._last_ring_mono = 0.0
        self._last_package_mono = 0.0
        self._last_person_mono = 0.0
        self._last_camera_person_mono: dict[str, float] = {}
        self._last_welcome_by_member: dict[str, float] = {}
        self._courier_followup_active = False

    @property
    def runtime_root(self) -> Path:
        return self.mp_dir.parents[1] if (self.mp_dir.name == "model-providers" and len(self.mp_dir.parents) >= 2) else self.mp_dir

    is_doorbell_trigger_entity = staticmethod(door_trigger)

    @classmethod
    def classify_trigger_entity(cls, entity_id: str) -> str | None:
        """Classify both doorbell triggers and general camera person-detection sensors."""
        doorbell_kind = cls.is_doorbell_trigger_entity(entity_id)
        if doorbell_kind is not None:
            return doorbell_kind
        eid = (entity_id or "").strip().lower()
        if not eid.startswith("binary_sensor."):
            return None
        obj = eid.split(".", 1)[1]
        if any(skip in obj for skip in ("occupancy", "count", "home", "zone", "away")):
            return None
        if re.search(r"(?:^|_)(?:person_detected|persoon_gedetecteerd|person|persoon)(?:_\d+)?$", obj):
            return "camera_person"
        return None

    def discover_doorbell_topology(self, states: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        rows = states if states is not None else ha_list_all_states(self.ha_url, self.ha_token)
        speaker_id = lcd_text_id = main_cam_id = pkg_cam_id = tts_engine = ""
        persons: list[dict[str, Any]] = []
        for r in rows:
            eid, st_val = str(r.get("entity_id") or ""), str(r.get("state") or "")
            low = eid.lower()
            if low.startswith("person."):
                persons.append(r)
            elif low.startswith("media_player.") and any(k in low for k in ("doorbell", "deurbel", "voordeur")) and "speaker" in low:
                if st_val != "unavailable" or not speaker_id:
                    speaker_id = eid
            elif low.startswith("text.") and any(k in low for k in ("doorbell", "deurbel")):
                lcd_text_id = eid
            elif low.startswith("camera.") and any(k in low for k in ("doorbell", "deurbel", "voordeur")):
                if "package" in low or "pakket" in low:
                    pkg_cam_id = eid
                elif "high" in low or not main_cam_id:
                    main_cam_id = eid
            elif low.startswith("tts.") and ("piper" in low or not tts_engine):
                tts_engine = eid
        # A tracker that is missing or starting up cannot establish that the house is empty.
        presence = {str(p.get("state") or "").lower() for p in persons}
        someone_home = "home" in presence if presence else True
        return {"speaker_entity_id": speaker_id, "lcd_text_entity_id": lcd_text_id, "main_camera_id": main_cam_id,
                "package_camera_id": pkg_cam_id, "tts_engine_id": tts_engine or "tts.piper",
                "someone_home": someone_home, "confirmed_away": presence == {"not_home"}}

    def speak_on_doorbell(self, speaker_entity_id: str, text: str, *, tts_engine_id: str = "tts.piper") -> bool:
        clean = (text or "").strip()
        if not speaker_entity_id or not clean:
            return False
        lan_ip = _detect_lan_ipv4()
        if lan_ip:
            try:
                synth = self._tts_synth(clean)
                if synth is not None and len(synth[0]) >= 256:
                    audio_bytes, mime = synth
                    ext = ".wav" if "wav" in mime else ".mp3"
                    tok = stage_doorbell_tts_clip(audio_bytes, mime, mp_dir=self.mp_dir)
                    media_url = f"http://{lan_ip}:{self.wizard_port}/internal/v1/appliance/doorbell-tts/{tok}{ext}"
                    if ha_invoke_service(
                        self.ha_url,
                        self.ha_token,
                        "media_player",
                        "play_media",
                        {"entity_id": speaker_entity_id, "media_content_id": media_url, "media_content_type": mime, "announce": True},
                    ):
                        return True
            except Exception:
                pass
        return ha_invoke_service(
            self.ha_url,
            self.ha_token,
            "tts",
            "speak",
            {"entity_id": tts_engine_id, "media_player_entity_id": speaker_entity_id, "message": clean, "language": "nl"},
        )

    def _door_scene(self, snap: Any) -> DoorScene:
        image = bytes(getattr(snap, "data", b"") or b"")
        timestamp = getattr(snap, "retrieved_at", None)
        if not image or not current(timestamp):
            return "unconfirmed"
        try:
            if self._vision_analyzer is not None:
                desc = self._vision_analyzer(image)
            else:
                from eva.operations.protect_highres_capture import fit_jpeg_within_limit

                bridge = HoloStageVisionBridge.from_runtime_settings()
                if len(image) > 1_100_000:
                    image = fit_jpeg_within_limit(image, max_bytes=1_100_000)
                desc = bridge.analyze_frame(image, media_type="image/jpeg", focus_hint=VISION_CHECK).summary_nl
            return visual_evidence(desc) if current(timestamp) else "unconfirmed"
        except Exception:
            return "unconfirmed"

    def _analyze_faces(self, image_bytes: bytes) -> tuple[list[dict[str, Any]], list[tuple[tuple[float, ...], dict[str, Any]]]]:
        """Match faces once; also return sharp unknown faces (with private embeddings) for the ledger."""
        fn: Any = getattr(self.face_store, "analyze_image_bytes_with_embeddings", None)
        if fn is not None:
            res: dict[str, Any] = fn(image_bytes)
            faces = list(res.get("faces") or [])
            cands = split_unknown_embeddings(faces)
            # Without a readable profile DB every resident would look "unknown": never ask in that case.
            return faces, (cands if res.get("profiles_ready", True) else [])
        return list(self.face_store.analyze_image_bytes(image_bytes).get("faces") or []), []

    def _record_snapshot_and_ask(
        self,
        snap_obj: Any,
        snap_bytes: bytes,
        *,
        area_id: str,
        cam_label: str,
        recognized_face: dict[str, Any] | None,
        unknown_cands: list[tuple[tuple[float, ...], dict[str, Any]]],
        source_kind: str,
        ask: bool = True,
    ) -> None:
        """Store the snapshot; when an unnamed face is sharp enough, ask the owner "Wie is dit?" once."""
        try:
            desc = ""
            if recognized_face is not None:
                sim_pct = max(0, min(100, round(int(recognized_face.get("similarity_ppm") or 0) / 10_000)))
                desc = f"Lokaal herkend via gezichtsherkenning: {recognized_face.get('person_label')} ({sim_pct}%)."
            if unknown_cands:
                desc = f"{desc} {unknown_scene_marker(cam_label)}".strip()
            entry = CameraSnapshotRingBuffer(self.mp_dir / "camera-snapshots").record_snapshot(
                snap_obj, area_id=area_id, camera_label=cam_label, scene_description=desc, source_kind=source_kind
            )
            snapshot_id = str((entry or {}).get("snapshot_id") or "")
            if not ask or len(unknown_cands) != 1 or not snapshot_id:
                return
            asks = self.unknown_faces.observe(unknown_cands, snapshot_id=snapshot_id, camera_label=cam_label)
            if not asks:
                return
            question = who_is_this_text(cam_label, snapshot_id)
            _append_wall_proactive_alert(
                self.mp_dir, title="Wie is dit?", text=question, kind="escalation_card", tier=2
            )
            self._notify_household_telegram(question, image_bytes=snap_bytes, owner_only=True)
        except Exception:
            pass

    def _notify_household_telegram(
        self, text: str, *, image_bytes: bytes | None = None, owner_only: bool = False
    ) -> int:
        return notify_household_telegram(
            bot_token=self.telegram_bot_token,
            household_status=self.hh.status(),
            photo_root=self.mp_dir / 'camera-snapshots',
            text=text,
            image_bytes=image_bytes,
            roles=frozenset({"gezinshoofd"}) if owner_only else frozenset({"gezinshoofd", "gezin"}),
        )

    def _dispatch_parallel(
        self,
        *,
        speaker_id: str,
        spoken: str,
        tts_id: str,
        wall_title: str,
        wall_text: str,
        wall_kind: str = "doorbell_alert",
        tg_text: str | None = None,
        snap_bytes: bytes = b"",
    ) -> tuple[int, str]:
        """Only report the requested phrase when Home Assistant accepted playback."""
        _append_wall_proactive_alert(self.mp_dir, title=wall_title, text=wall_text, kind=wall_kind)
        if tg_text is None:
            accepted = self.speak_on_doorbell(speaker_id, spoken, tts_engine_id=tts_id)
            return 0, spoken if accepted else ""
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_spk = pool.submit(self.speak_on_doorbell, speaker_id, spoken, tts_engine_id=tts_id)
            f_tg = pool.submit(self._notify_household_telegram, tg_text, image_bytes=snap_bytes)
            return int(f_tg.result()), spoken if f_spk.result() else ""

    def handle_trigger(
        self,
        trigger_kind: str,
        *,
        entity_id: str = "",
        stop_event: threading.Event | None = None,
        burst_offsets: tuple[float, ...] = (),
        followup_poll_s: float = 4.0,
        followup_max_wait_s: float = 44.0,
    ) -> dict[str, Any]:
        if entity_id and door_trigger(entity_id) != trigger_kind:
            return {"status": "ignored", "trigger": trigger_kind}
        now_m = time.monotonic()
        with self._lock:
            if trigger_kind == "ring":
                if self._last_ring_mono > 0.0 and (now_m - self._last_ring_mono) < _DOORBELL_RING_COOLDOWN_S:
                    return {"status": "debounced", "trigger": trigger_kind}
                self._last_ring_mono = now_m
            elif trigger_kind == "package":
                if self._last_package_mono > 0.0 and (now_m - self._last_package_mono) < _PACKAGE_DETECT_COOLDOWN_S:
                    return {"status": "debounced", "trigger": trigger_kind}
                self._last_package_mono = now_m
            else:
                if ((self._last_ring_mono and now_m - self._last_ring_mono < _DOORBELL_RING_COOLDOWN_S)
                        or (self._last_package_mono and now_m - self._last_package_mono < _PACKAGE_DETECT_COOLDOWN_S)):
                    return {"status": "superseded", "trigger": trigger_kind}
                if self._last_person_mono > 0.0 and (now_m - self._last_person_mono) < _PERSON_DETECT_COOLDOWN_S:
                    return {"status": "debounced", "trigger": trigger_kind}
                self._last_person_mono = now_m

        topo = self.discover_doorbell_topology()
        speaker_id, lcd_id, tts_id = topo["speaker_entity_id"], topo["lcd_text_entity_id"], topo["tts_engine_id"]
        someone_home = bool(topo["someone_home"])

        def door_frame():
            snap_bytes = b""
            snap_obj: Any = None
            cam_label = "Voordeur"
            try:
                cam_target = topo["main_camera_id"] or None
                snap_obj, cam_label = self._capture_snapshot(camera_entity_id=cam_target, area_or_hint="voordeur" if not cam_target else None)
                snap_bytes = bytes(getattr(snap_obj, "data", b"") or b"")
            except Exception:
                snap_bytes = b""

            if snap_bytes:
                try:
                    from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
                    from eva.operations.protect_highres_capture import capture_protect_highres_frame, image_dimensions

                    w_px, h_px = image_dimensions(snap_bytes)
                    if w_px < 1280 or h_px < 720:
                        hr_fn = self._capture_highres or capture_protect_highres_frame
                        hr = hr_fn(
                            camera_hint=cam_label,
                            camera_entity_id=topo["main_camera_id"] or "",
                            runtime_root=self.runtime_root,
                        )
                        if hr is not None:
                            hr_bytes, hr_ct, hr_name = hr
                            hr_w, hr_h = image_dimensions(hr_bytes)
                            if hr_w > w_px or hr_h > h_px:
                                norm_ct = "image/jpeg" if hr_bytes.startswith(b"\xff\xd8\xff") else (hr_ct or "image/jpeg")
                                upgraded_obj = CameraSnapshot(
                                    topo["main_camera_id"] or "camera.voordeur",
                                    norm_ct,
                                    hr_bytes,
                                    datetime.now(UTC),
                                )
                                snap_obj = upgraded_obj
                                snap_bytes = hr_bytes
                                cam_label = hr_name or cam_label
                except Exception:
                    pass

            return snap_bytes, snap_obj, cam_label

        frame, recognized_face = capture_person(
            door_frame, self._analyze_faces, burst_offsets if trigger_kind == "person" else (), stop_event)
        if stop_event is not None and stop_event.is_set():
            return {"status": "cancelled"}
        if trigger_kind == "person":
            with self._lock:
                if max(self._last_ring_mono, self._last_package_mono) > now_m:
                    return {"status": "superseded", "trigger": trigger_kind}
        snap_bytes, snap_obj, cam_label = (frame.data, frame.snapshot, frame.label) if frame else (b"", None, "Voordeur")
        faces, unknown_cands = (frame.faces, frame.unknown) if frame else ([], [])
        usable = bool(frame and frame.quality())
        if snap_bytes:
            try:
                # Outdoor doorbell camera sightings must NOT activate the indoor bystander privacy shield
                # for couriers, passersby, or visitors; only forward verified active household members.
                hh_faces: list[Any] = [
                    {str(k): v for k, v in f.items() if k not in {"role", "member_id"}}
                    for f in faces
                    if isinstance(f, dict)
                    and f is recognized_face
                    and f.get("role") in {"gezinshoofd", "gezin"}
                ]
                if hh_faces:
                    self.biometrics.observe_camera_frame(source_id=topo["main_camera_id"] or "camera.voordeur", room_id="gang", faces=hh_faces)
            except Exception:
                pass
        if snap_bytes and snap_obj is not None and (trigger_kind != "person" or usable):
            self._record_snapshot_and_ask(
                snap_obj, snap_bytes, area_id="voordeur", cam_label=cam_label, recognized_face=recognized_face,
                unknown_cands=unknown_cands, source_kind="doorbell_reflex",
                ask=trigger_kind == "person" and someone_home and usable,
            )

        if recognized_face is not None and recognized_face.get("role") in {"gezinshoofd", "gezin"}:
            name = str(recognized_face.get("person_label") or "thuis")
            mid = str(recognized_face.get("member_id") or name.lower())
            with self._lock:
                last_w = self._last_welcome_by_member.get(mid, 0.0)
                if trigger_kind != "ring" and last_w > 0.0 and (now_m - last_w) < _RESIDENT_WELCOME_COOLDOWN_S:
                    return {"status": "resident_cooldown", "person": name}
                self._last_welcome_by_member[mid] = now_m
            spoken = f"Welkom thuis, {name}!"
            _, spoken = self._dispatch_parallel(
                speaker_id=speaker_id, spoken=spoken, tts_id=tts_id,
                wall_title="Welkom thuis", wall_text=spoken, wall_kind="resident_arrival",
            )
            return {"status": "resident_welcomed", "person": name, "spoken": spoken}

        if recognized_face is not None:
            name = str(recognized_face.get("person_label") or "Bekende")
            spoken = "Hoi! Ik geef even door dat er iemand voor de deur staat."
            alert = f"🔔 Volgens mij staat {name} bij de voordeur."
            tg_sent, spoken = self._dispatch_parallel(
                speaker_id=speaker_id, spoken=spoken, tts_id=tts_id,
                wall_title="Bekende aan de deur", wall_text=alert, tg_text=alert, snap_bytes=snap_bytes,
            )
            return {"status": "known_visitor_handled", "person": name, "someone_home": someone_home, "spoken": spoken, "telegram_sent": tg_sent}

        # Presence trackers can lag a resident's arrival. Motion alone is never a delivery.
        if trigger_kind not in {"ring", "package"}:
            return {"status": "quiet_person_observed" if someone_home else "away_person_observed",
                    "someone_home": someone_home, "is_courier": False}

        # A detector can wake the camera. It cannot identify a courier, even if it is still on.
        scene = (self._ring_observation.check(lambda: self._door_scene(snap_obj))
                 if trigger_kind == "ring" else self._door_scene(snap_obj))
        if trigger_kind == "package" and scene == "unconfirmed" and topo.get("package_camera_id"):
            try:
                package_view, _ = self._capture_snapshot(camera_entity_id=topo["package_camera_id"])
                if self._door_scene(package_view) in {"courier", "parcel"}:
                    scene = "parcel"  # the floor view cannot identify who is at the door
                    snap_bytes = package_view.data
            except Exception:
                pass
        is_courier = scene == "courier"
        if trigger_kind == "package" and not is_courier:
            if scene != "parcel":
                return {"status": "unconfirmed_package", "is_courier": False}
            alert = "📦 Ik zie een pakket bij de voordeur."
            _append_wall_proactive_alert(self.mp_dir, title="Voordeur", text=alert, kind="doorbell_alert")
            tg_sent = self._notify_household_telegram(alert, image_bytes=snap_bytes)
            return {"status": "parcel_seen", "is_courier": False, "telegram_sent": tg_sent}

        if not topo.get("confirmed_away") or not is_courier:
            spoken = "Hoi! Ik geef even door dat er iemand voor de deur staat."
            alert = "📦 Pakketbezorger aan de voordeur!" if is_courier else "🔔 Er is aangebeld bij de voordeur!"
            tg_sent, spoken = self._dispatch_parallel(
                speaker_id=speaker_id, spoken=spoken, tts_id=tts_id,
                wall_title="Voordeur", wall_text=alert, tg_text=alert, snap_bytes=snap_bytes,
            )
            return {"status": "someone_home_notified" if someone_home else "visitor_notified",
                    "is_courier": is_courier, "spoken": spoken, "telegram_sent": tg_sent}

        spoken = "Hoi! Wil je het pakketje achter in de schuur leggen?"
        alert = "📦 Er staat een bezorger met een pakket bij de voordeur."
        if lcd_id:
            ha_invoke_service(self.ha_url, self.ha_token, "text", "set_value", {"entity_id": lcd_id, "value": "PAKKET -> SCHUUR"})
        tg_sent, spoken = self._dispatch_parallel(
            speaker_id=speaker_id, spoken=spoken, tts_id=tts_id,
            wall_title="Voordeur", wall_text=alert, tg_text=alert,
            snap_bytes=snap_bytes,
        )
        if followup_max_wait_s > 0:
            self._start_courier_followup(
                speaker_id=speaker_id,
                lcd_id=lcd_id,
                tts_id=tts_id,
                cam_id=topo["package_camera_id"] or topo["main_camera_id"],
                stop_event=stop_event,
                poll_s=followup_poll_s,
                max_wait_s=followup_max_wait_s,
            )
        return {"status": "away_courier_instructed" if spoken else "away_courier_observed",
                "is_courier": is_courier, "spoken": spoken, "telegram_sent": tg_sent}

    def _resolve_camera_for_sensor(
        self, entity_id: str, friendly_name: str, states: list[dict[str, Any]]
    ) -> tuple[str, str]:
        from eva.operations.protect_highres_capture import resolve_sensor_camera_hint

        hint = resolve_sensor_camera_hint(entity_id, friendly_name)
        hint_low = hint.casefold()
        suffix_m = re.search(r"(_\d+)$", (entity_id or "").strip().lower())
        want_suffix = suffix_m.group(1) if suffix_m else ""
        cams: list[tuple[int, str, str]] = []
        for r in states:
            eid = str(r.get("entity_id") or "")
            low = eid.lower()
            if not low.startswith("camera.") or "low_resolution" in low or "valetudo" in low or "package" in low:
                continue
            if str(r.get("state") or "") == "unavailable":
                continue
            raw_attrs = r.get("attributes")
            attrs: dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
            fname = str(attrs.get("friendly_name") or eid)
            hay = f"{eid} {fname}".casefold()
            score = 0
            if hint_low and hint_low in fname.casefold():
                score += 40
            if hint_low and hint_low in low:
                score += 25
            for tok in re.split(r"[^a-z0-9]+", hint_low):
                if len(tok) >= 2 and tok in hay:
                    score += 10
            if want_suffix:
                score += 20 if low.endswith(want_suffix) else -15
            elif re.search(r"_\d+$", low):
                score -= 10
            if "high" in low:
                score += 5
            if score > 0:
                cams.append((score, eid, re.sub(r"\s+High resolution channel$", "", fname, flags=re.IGNORECASE).strip() or fname))
        if cams:
            cams.sort(key=lambda x: x[0], reverse=True)
            return cams[0][1], cams[0][2]
        return "", hint or entity_id

    def handle_camera_person_trigger(
        self,
        *,
        entity_id: str,
        friendly_name: str = "",
        stop_event: threading.Event | None = None,
        followup_retry_delay_s: float = 0.0,
        burst_offsets: tuple[float, ...] = (),
    ) -> dict[str, Any]:
        """Event-driven face recognition for non-doorbell cameras (0% idle CPU, high-res on person)."""
        now_m = time.monotonic()
        key = (entity_id or "").strip().lower()
        with self._lock:
            last_m = self._last_camera_person_mono.get(key, 0.0)
            if last_m > 0.0 and (now_m - last_m) < _CAMERA_PERSON_COOLDOWN_S:
                return {"status": "debounced", "trigger": "camera_person", "entity_id": entity_id}
            self._last_camera_person_mono[key] = now_m

        states = ha_list_all_states(self.ha_url, self.ha_token)
        topo = self.discover_doorbell_topology(states)
        someone_home = bool(topo["someone_home"])
        cam_eid, cam_label = self._resolve_camera_for_sensor(entity_id, friendly_name, states)

        from datetime import UTC, datetime
        from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
        from eva.operations.protect_highres_capture import capture_protect_highres_frame, image_dimensions

        rt_root = self.runtime_root
        hr_fn = self._capture_highres or capture_protect_highres_frame

        def _grab_once() -> tuple[bytes, Any, str]:
            raw_b = b""
            s_obj: Any = None
            lbl = cam_label
            try:
                hr = hr_fn(camera_hint=lbl, camera_entity_id=cam_eid, runtime_root=rt_root)
            except Exception:
                hr = None
            if hr is not None:
                hr_bytes, hr_ct, hr_name = hr
                raw_b = hr_bytes
                lbl = hr_name or lbl
                try:
                    s_obj = CameraSnapshot(
                        cam_eid or f"camera.{re.sub(r'[^a-z0-9_]+', '_', lbl.lower()).strip('_') or 'protect'}",
                        "image/jpeg" if hr_bytes.startswith(b"\xff\xd8\xff") else hr_ct,
                        hr_bytes,
                        datetime.now(UTC),
                    )
                except Exception:
                    raw_b, s_obj = b"", None
            if not raw_b and cam_eid:
                try:
                    s_obj, cap_lbl = self._capture_snapshot(camera_entity_id=cam_eid)
                    raw_b = bytes(getattr(s_obj, "data", b"") or b"")
                    lbl = cap_lbl or lbl
                except Exception:
                    raw_b = b""
            return raw_b, s_obj, lbl

        offsets = burst_offsets or ((followup_retry_delay_s,) if followup_retry_delay_s > 0 else ())
        frame, recognized_face = capture_person(_grab_once, self._analyze_faces, offsets, stop_event)
        if frame is None:
            return {"status": "no_snapshot", "trigger": "camera_person", "camera": cam_label}
        snap_bytes, snap_obj, cam_label = frame.data, frame.snapshot, frame.label
        w_px, h_px = image_dimensions(snap_bytes)
        faces, unknown_cands = frame.faces, frame.unknown
        usable = bool(frame.quality())
        try:
            # Outdoor camera sightings must NOT activate the indoor bystander privacy shield
            # for passersby or visitors; only forward verified active household members.
            hh_faces: list[Any] = [
                {str(k): v for k, v in f.items() if k not in {"role", "member_id"}}
                for f in faces
                if isinstance(f, dict)
                and f is recognized_face
                and f.get("role") in {"gezinshoofd", "gezin"}
            ]
            if hh_faces:
                self.biometrics.observe_camera_frame(source_id=cam_eid or cam_label, room_id=cam_label, faces=hh_faces)
        except Exception:
            pass

        if snap_obj is not None and (usable or recognized_face):
            self._record_snapshot_and_ask(
                snap_obj, snap_bytes, area_id=cam_label, cam_label=cam_label, recognized_face=recognized_face,
                unknown_cands=unknown_cands, source_kind="camera_person_reflex",
                ask=someone_home and usable,
            )

        if recognized_face is not None and recognized_face.get("role") in {"gezinshoofd", "gezin"}:
            name = str(recognized_face.get("person_label") or "thuis")
            mid = str(recognized_face.get("member_id") or name.lower())
            with self._lock:
                last_w = self._last_welcome_by_member.get(mid, 0.0)
                if last_w > 0.0 and (now_m - last_w) < _RESIDENT_WELCOME_COOLDOWN_S:
                    return {"status": "resident_cooldown", "person": name, "camera": cam_label}
                self._last_welcome_by_member[mid] = now_m
            msg = f"Hoi {name}! Ik zie je bij {clean_camera_label(cam_label)}."
            _append_wall_proactive_alert(self.mp_dir, title=f"Gezien bij {clean_camera_label(cam_label)}", text=msg, kind="camera_resident_arrival")
            return {"status": "camera_resident_recognized", "person": name, "camera": cam_label, "width_px": w_px, "height_px": h_px}

        if recognized_face is not None:
            name = str(recognized_face.get("person_label") or "Bekende")
            mid = str(recognized_face.get("member_id") or name.lower())
            with self._lock:
                last_w = self._last_welcome_by_member.get(mid, 0.0)
                if last_w > 0.0 and (now_m - last_w) < _RESIDENT_WELCOME_COOLDOWN_S:
                    return {"status": "visitor_cooldown", "person": name, "camera": cam_label}
                self._last_welcome_by_member[mid] = now_m
            alert = f"👋 Ik denk dat ik {name} zag bij {clean_camera_label(cam_label)}. Het gezinshoofd kan de naam corrigeren via ‘Beantwoorden’ op deze foto."
            _append_wall_proactive_alert(self.mp_dir, title=f"Bekende bij {cam_label}", text=alert, kind="camera_known_visitor")
            tg_sent = self._notify_household_telegram(alert, image_bytes=snap_bytes)
            return {"status": "camera_known_visitor_recognized", "person": name, "camera": cam_label, "telegram_sent": tg_sent}

        if not someone_home:
            alert = f"👀 De camera bij {clean_camera_label(cam_label)} meldde een persoon. Ik kon niet goed zien wie."
            _append_wall_proactive_alert(self.mp_dir, title=f"Melding {cam_label}", text=alert, kind="camera_away_person")
            tg_sent = self._notify_household_telegram(alert, image_bytes=snap_bytes if usable else None)
            return {"status": "camera_away_person_notified", "camera": cam_label, "telegram_sent": tg_sent}

        return {"status": "camera_quiet_person_observed", "camera": cam_label, "someone_home": True, "width_px": w_px, "height_px": h_px}

    def _start_courier_followup(
        self,
        *,
        speaker_id: str,
        lcd_id: str,
        tts_id: str,
        cam_id: str,
        stop_event: threading.Event | None,
        poll_s: float,
        max_wait_s: float,
    ) -> None:
        with self._lock:
            if self._courier_followup_active:
                return
            self._courier_followup_active = True

        def _worker() -> None:
            try:
                started_m = time.monotonic()
                since = datetime.now(UTC)
                deadline = started_m + max_wait_s
                thanked = False
                previous: dict[str, dict[str, Any]] = {}
                while time.monotonic() < deadline:
                    if stop_event is not None and stop_event.wait(poll_s):
                        return
                    if stop_event is None:
                        time.sleep(poll_s)
                    if stop_event is not None and stop_event.is_set():
                        return
                    readings = package_readings(ha_list_all_states(self.ha_url, self.ha_token), cam_id)
                    if any(fresh_transition(eid, str(previous.get(eid, {}).get("state") or ""), row, since=since)
                           for eid, row in readings.items()):
                        thanked = self.speak_on_doorbell(speaker_id, "Super, dankjewel en een fijne dag!", tts_engine_id=tts_id)
                        break
                    previous = readings
                if stop_event is not None and stop_event.is_set():
                    return
                if lcd_id:
                    ha_invoke_service(self.ha_url, self.ha_token, "text", "set_value", {"entity_id": lcd_id, "value": "WELCOME"})
                if thanked:
                    after_bytes = b""
                    if cam_id:
                        try:
                            s2, _ = self._capture_snapshot(camera_entity_id=cam_id)
                            after_bytes = bytes(getattr(s2, "data", b"") or b"")
                        except Exception:
                            after_bytes = b""
                    self._notify_household_telegram(
                        "Vervolg voordeur. De pakketsensor bij de deur is zojuist geactiveerd.",
                        image_bytes=after_bytes or None,
                    )
            finally:
                with self._lock:
                    self._courier_followup_active = False

        threading.Thread(target=_worker, name="eva-courier-followup", daemon=True).start()


def start_doorbell_reflex_daemon_from_env(stop_event: threading.Event) -> threading.Thread | None:
    """Start background Home Assistant WebSocket listener for instant (`0s`) doorbell/camera reflexes."""
    if os.environ.get("EVA_DOORBELL_REFLEX_ENABLED", "true").strip().lower() in {"0", "false", "no", "off"}:
        return None
    ha_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
    ha_tok_file = os.environ.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "").strip()
    if not ha_url or not ha_tok_file or not Path(ha_tok_file).is_file():
        return None
    tg_tok_file = os.environ.get("EVA_TELEGRAM_BOT_TOKEN_FILE", "").strip()
    tg_tok = Path(tg_tok_file).read_text(encoding="utf-8").strip() if tg_tok_file and Path(tg_tok_file).is_file() else ""
    parsed = urlsplit(ha_url)
    ws_url = urlunsplit(("wss" if parsed.scheme == "https" else "ws", parsed.netloc, f"{parsed.path.rstrip('/')}/api/websocket", "", ""))

    def _loop() -> None:
        from websockets.sync.client import connect

        backoff = 2.0
        while not stop_event.is_set():
            try:
                ha_tok = Path(ha_tok_file).read_text(encoding="utf-8").strip()
                ctrl = DoorbellReflexController(ha_url=ha_url, ha_token=ha_tok, telegram_bot_token=tg_tok)
                with connect(ws_url, open_timeout=6, close_timeout=2, max_size=2_097_152, ping_interval=20, ping_timeout=10) as ws:
                    ws.recv(timeout=5)
                    ws.send(json.dumps({"type": "auth", "access_token": ha_tok}))
                    if json.loads(ws.recv(timeout=5)).get("type") != "auth_ok":
                        if stop_event.wait(60.0):
                            return
                        continue
                    ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
                    ack = json.loads(ws.recv(timeout=5))
                    if ack.get("type") != "result" or ack.get("id") != 1 or ack.get("success") is not True:
                        raise RuntimeError("Camera event subscription failed")
                    print("Eva camera reflex subscribed to Home Assistant state changes", flush=True)
                    backoff = 2.0
                    while not stop_event.is_set():
                        try:
                            raw = ws.recv(timeout=1.5)
                        except TimeoutError:
                            continue
                        frame = json.loads(raw)
                        if frame.get("type") != "event":
                            continue
                        data = (frame.get("event") or {}).get("data") or {}
                        eid = str(data.get("entity_id") or "")
                        new_state_obj = data.get("new_state") or {}
                        new_s = str(new_state_obj.get("state") or "")
                        old_s = str((data.get("old_state") or {}).get("state") or "")
                        if not eid or not new_s or new_s == old_s:
                            continue
                        raw_ns_attrs = new_state_obj.get("attributes")
                        attrs: dict[str, Any] = raw_ns_attrs if isinstance(raw_ns_attrs, dict) else {}
                        # Dispatch to persistent Eva extensions (`/var/lib/eva2-local/extensions/`, #325)
                        from eva.operations.eva_extensions import EvaExtensionManager, dispatch_ha_state_change_to_extensions

                        if EvaExtensionManager(ctrl.runtime_root).has_matching_extension(
                            entity_id=eid, old_state=old_s, new_state=new_s
                        ):
                            threading.Thread(
                                target=dispatch_ha_state_change_to_extensions,
                                args=(ctrl.runtime_root,),
                                kwargs={"entity_id": eid, "old_state": old_s, "new_state": new_s, "attributes": attrs},
                                daemon=True,
                                name="eva-extension-dispatch",
                            ).start()
                        # Fan out HA state transitions to EvaHeartbeat optional smart-home/arrival triggers (#101)
                        try:
                            from eva.application.eva_heartbeat import dispatch_ha_state_to_heartbeat

                            dispatch_ha_state_to_heartbeat(
                                entity_id=eid, old_state=old_s, new_state=new_s, attributes=attrs
                            )
                        except Exception:
                            pass
                        kind = ctrl.classify_trigger_entity(eid)
                        if kind is None or new_s in {"unavailable", "unknown", "off"}:
                            continue
                        if kind != "camera_person" and not fresh_transition(eid, old_s, new_state_obj):
                            continue
                        if kind == "camera_person":
                            fname = str(attrs.get("friendly_name") or "")
                            threading.Thread(
                                target=ctrl.handle_camera_person_trigger,
                                kwargs={
                                    "entity_id": eid,
                                    "friendly_name": fname,
                                    "stop_event": stop_event,
                                    "burst_offsets": PERSON_OFFSETS,
                                },
                                daemon=True,
                                name="eva-camera-person",
                            ).start()
                        else:
                            threading.Thread(
                                target=ctrl.handle_trigger,
                                args=(kind,),
                                kwargs={"entity_id": eid, "stop_event": stop_event, "burst_offsets": PERSON_OFFSETS},
                                daemon=True,
                                name=f"eva-doorbell-{kind}",
                            ).start()
            except Exception:
                if stop_event.wait(backoff):
                    return
                backoff = min(backoff * 2.0, 30.0)

    t = threading.Thread(target=_loop, name="eva-doorbell-reflex", daemon=True)
    t.start()
    return t


__all__ = [
    "DoorbellReflexController",
    "read_doorbell_tts_clip",
    "stage_doorbell_tts_clip",
    "start_doorbell_reflex_daemon_from_env",
]
