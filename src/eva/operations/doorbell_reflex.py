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
from eva.application.task_runtime import engine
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
from eva.operations.camera_frames import PERSON_OFFSETS, LocalObservation
from eva.operations.protect_person import select_person
from eva.operations.doorbell_evidence import (
    DoorScene, RingObservation, VISION_CHECK, current, door_trigger, fresh_transition, package_readings, visual_evidence,
)
from eva.operations.unknown_face_ledger import (
    UnknownFaceLedger,
    camera_place,
    unknown_scene_marker,
    who_is_this_text,
)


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
        return doorbell_kind if doorbell_kind is not None else engine().presence_trigger(entity_id or "")

    def discover_doorbell_topology(self, states: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        rows = states if states is not None else ha_list_all_states(self.ha_url, self.ha_token)
        return engine().presence_topology(rows)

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

    def _analyze_faces(self, image_bytes: bytes) -> LocalObservation:
        """Local evidence for a single burst. No private vector goes to presence or notifications."""
        fn = getattr(self.face_store, "analyze_image_bytes_with_embeddings", None)
        if fn is None:
            fn = self.face_store.analyze_image_bytes
        return LocalObservation(fn(image_bytes))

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

    def _grab_frame(self, entity: str, label: str, *, door: bool) -> tuple[bytes, Any, str]:
        """A doorbell requires a live HA frame before an upgrade. Other cameras prefer Protect."""
        from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
        from eva.operations.protect_highres_capture import capture_protect_highres_frame, image_dimensions

        def ha_frame():
            try:
                if door:
                    snap, name = self._capture_snapshot(camera_entity_id=entity or None, area_or_hint=None if entity else "voordeur")
                else:
                    snap, name = self._capture_snapshot(camera_entity_id=entity or None)
                return bytes(getattr(snap, "data", b"") or b""), snap, name or label
            except Exception:
                return b"", None, label

        fallback = (b"", None, label)
        try:
            if door:
                fallback = ha_frame()
                raw, _, label = fallback
                if not raw:
                    return fallback
                width, height = image_dimensions(raw)
                if width >= 1280 and height >= 720:
                    return fallback

            capture = self._capture_highres or capture_protect_highres_frame
            frame = capture(camera_hint=label, camera_entity_id=entity, runtime_root=self.runtime_root)
            if frame:
                raw, mime, name = frame
                if door:
                    w, h = image_dimensions(raw)
                    if w <= width and h <= height:
                        return fallback
                    mime = mime or "image/jpeg"
                label = name or label
                if raw:
                    slug = "voordeur" if door else re.sub(r"[^a-z0-9_]+", "_", label.lower()).strip("_") or "protect"
                    mime = "image/jpeg" if raw.startswith(b"\xff\xd8\xff") else mime
                    return raw, CameraSnapshot(entity or f"camera.{slug}", mime, raw, datetime.now(UTC)), label
        except Exception:
            pass
        return ha_frame() if not door and entity else fallback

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
        if (trigger_kind not in {"ring", "package", "person"}
                or (entity_id and door_trigger(entity_id) != trigger_kind)):
            return {"status": "ignored", "trigger": trigger_kind}
        now_m = time.monotonic()
        with self._lock:
            blocked = engine().presence_reserve(self, trigger_kind, entity_id, now_m)
        if blocked:
            return blocked
        topo = self.discover_doorbell_topology()

        def door_frame():
            return self._grab_frame(topo["main_camera_id"], "Voordeur", door=True)

        frame, recognized_face = select_person(self, door_frame, burst_offsets if trigger_kind == "person" else (),
                                                stop_event, topo["main_camera_id"], "Voordeur")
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
            self._observe_resident(faces, recognized_face, topo["main_camera_id"] or "camera.voordeur", "gang")
        if snap_bytes and snap_obj is not None and (trigger_kind != "person" or usable):
            self._record_snapshot_and_ask(
                snap_obj, snap_bytes, area_id="voordeur", cam_label=cam_label, recognized_face=recognized_face,
                unknown_cands=unknown_cands, source_kind="doorbell_reflex",
                ask=trigger_kind == "person" and topo["someone_home"] and usable,
            )

        # Image evidence is only needed for a ring or package without a recognized person.
        scene = "unconfirmed"
        if recognized_face is None and trigger_kind in {"ring", "package"}:
            scene = (self._ring_observation.check(lambda: self._door_scene(snap_obj))
                     if trigger_kind == "ring" else self._door_scene(snap_obj))
        if recognized_face is None and trigger_kind == "package" and scene == "unconfirmed" and topo.get("package_camera_id"):
            try:
                package_view, _ = self._capture_snapshot(camera_entity_id=topo["package_camera_id"])
                if self._door_scene(package_view) in {"courier", "parcel"}:
                    scene = "parcel"  # the floor view cannot identify who is at the door
                    snap_bytes = package_view.data
            except Exception:
                pass
        with self._lock:
            plan = engine().presence_action(
                self._last_welcome_by_member, now_m, trigger_kind, recognized_face, topo,
                scene, "", "", (0, 0), usable)
        result = self._deliver_action(plan, topo, snap_bytes)
        if plan.get("followup") and followup_max_wait_s > 0:
            self._start_courier_followup(
                speaker_id=topo["speaker_entity_id"], lcd_id=topo["lcd_text_entity_id"],
                tts_id=topo["tts_engine_id"], cam_id=topo["package_camera_id"] or topo["main_camera_id"],
                stop_event=stop_event, poll_s=followup_poll_s, max_wait_s=followup_max_wait_s)
        return result

    def _observe_resident(self, faces, recognized, source_id, room_id):
        # Outdoor visitors cannot engage the indoor privacy shield.
        try:
            face = engine().presence_resident(faces, recognized)
            if face is not None:
                self.biometrics.observe_camera_frame(source_id=source_id, room_id=room_id, faces=[face])
        except Exception:
            pass

    def _deliver_action(self, plan, topo, snapshot):
        """Keep actuator results separate from the proposed announcements."""
        result = plan["result"]
        if "title" not in plan:
            return result
        alert, title, kind = plan["message"], plan["title"], plan["kind"]
        image = snapshot if plan["photo"] else None
        if not plan["speech"]:
            _append_wall_proactive_alert(self.mp_dir, title=title, text=alert, kind=kind)
            if plan["telegram"]:
                result["telegram_sent"] = self._notify_household_telegram(alert, image_bytes=image)
            return result

        lcd_id = topo["lcd_text_entity_id"]
        if plan.get("followup") and lcd_id:
            ha_invoke_service(self.ha_url, self.ha_token, "text", "set_value",
                              {"entity_id": lcd_id, "value": "PAKKET -> SCHUUR"})
        sent, spoken = self._dispatch_parallel(
            speaker_id=topo["speaker_entity_id"], spoken=plan["speech"], tts_id=topo["tts_engine_id"],
            wall_title=title, wall_text=alert, wall_kind=kind,
            tg_text=alert if plan["telegram"] else None, snap_bytes=image or b"")
        result["spoken"] = spoken
        if plan["telegram"]:
            result["telegram_sent"] = sent
        if plan.get("followup") and spoken:
            result["status"] = "away_courier_instructed"
        return result

    def _resolve_camera_for_sensor(
        self, entity_id: str, friendly_name: str, states: list[dict[str, Any]]
    ) -> tuple[str, str]:
        from eva.operations.protect_highres_capture import resolve_sensor_camera_hint

        hint = resolve_sensor_camera_hint(entity_id, friendly_name)
        return engine().presence_camera(entity_id, hint, states)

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
        with self._lock:
            blocked = engine().presence_reserve(self, "camera_person", entity_id, now_m)
        if blocked:
            return blocked

        states = ha_list_all_states(self.ha_url, self.ha_token)
        topo = self.discover_doorbell_topology(states)
        someone_home = bool(topo["someone_home"])
        cam_eid, cam_label = self._resolve_camera_for_sensor(entity_id, friendly_name, states)

        from eva.operations.protect_highres_capture import image_dimensions

        def _grab_once() -> tuple[bytes, Any, str]:
            return self._grab_frame(cam_eid, cam_label, door=False)

        offsets = burst_offsets or ((followup_retry_delay_s,) if followup_retry_delay_s > 0 else ())
        frame, recognized_face = select_person(self, _grab_once, offsets, stop_event, cam_eid, cam_label)
        if frame is None:
            return {"status": "no_snapshot", "trigger": "camera_person", "camera": cam_label}
        snap_bytes, snap_obj, cam_label = frame.data, frame.snapshot, frame.label
        w_px, h_px = image_dimensions(snap_bytes)
        faces, unknown_cands = frame.faces, frame.unknown
        usable = bool(frame.quality())
        self._observe_resident(faces, recognized_face, cam_eid or cam_label, cam_label)

        if snap_obj is not None and (usable or recognized_face):
            self._record_snapshot_and_ask(
                snap_obj, snap_bytes, area_id=cam_label, cam_label=cam_label, recognized_face=recognized_face,
                unknown_cands=unknown_cands, source_kind="camera_person_reflex",
                ask=someone_home and usable,
            )

        place = camera_place(cam_label) if recognized_face is not None or not someone_home else ""
        with self._lock:
            plan = engine().presence_action(
                self._last_welcome_by_member, now_m, "camera_person", recognized_face, topo,
                "", cam_label, place, (w_px, h_px), usable)
        return self._deliver_action(plan, topo, snap_bytes)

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
                        "Ik kreeg nog een melding bij de voordeur. Ik kan niet zien of er iets ligt.",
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
                        transition = engine().presence_transition(json.loads(raw))
                        if transition is None:
                            continue
                        eid, old_s, new_s, new_state_obj, attrs = transition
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

                            from eva.contracts.canonical_json import canonical_sha256

                            dispatch_ha_state_to_heartbeat(
                                entity_id=eid, old_state=old_s, new_state=new_s, attributes=attrs,
                                binding=canonical_sha256([ws_url, ha_tok, eid]),
                                changed=new_state_obj.get("last_changed"),
                            )
                        except Exception:
                            pass
                        kind = ctrl.classify_trigger_entity(eid)
                        if kind is None or new_s in {"unavailable", "unknown", "off"}:
                            continue
                        if not fresh_transition(eid, old_s, new_state_obj):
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
