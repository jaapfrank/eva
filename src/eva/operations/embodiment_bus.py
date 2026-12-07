"""Unified SensoryFrame -> Brain -> ActuatorIntent bus with emergency-stop & driver gating (#196).

Provides one hardware-agnostic I/O bus so Eva Core treats observations from a wall tablet,
doorbell camera, or future mobile robot chassis identically (`EvaSensoryFrame/v1`), and routes
speech, screen cards, smart-home controls, and plug-in physical robot drivers (`LeRobot`,
`Reachy`, `ROS2`) through `EvaActuatorIntent/v1` with fail-closed E-Stop protection.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable, Mapping, Protocol, Sequence
from uuid import uuid4

from eva.contracts.embodiment import (
    ActuatorIntent,
    ActuatorKind,
    SensoryFrame,
    SensorySourceKind,
    normalize_actuator_intent,
    normalize_sensory_frame,
)
from eva.operations.ha_headless_pairing import is_headless_ha_blocked
from eva.operations.mcp_plugins.common import (
    atomic_write_private_blob,
    ensure_private_dir,
    private_file_lock,
)

_PRE_LLM_SECRET_CMD_RE = re.compile(r"^/(?:kluis|wachtwoord|vault)(?:\s|$)", re.IGNORECASE)


def is_pre_llm_secret_command(text: str) -> bool:
    return bool(_PRE_LLM_SECRET_CMD_RE.match((text or "").lstrip()))


def sanitize_embodiment_id(raw: Any, *, fallback: str = "woonkamer") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:-]+", "_", str(raw or "").strip()).strip("_.:-")
    if not cleaned or not cleaned[0].isalnum():
        return fallback
    return cleaned[:128]


class EmbodimentActuatorDriver(Protocol):
    driver_id: str
    supported_kinds: frozenset[ActuatorKind]

    def execute(self, intent: dict[str, Any]) -> dict[str, Any]: ...
    def emergency_stop(self) -> None: ...


def _utc_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _safe_ppm(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(-1_000_000, min(1_000_000, int(value)))
    except (TypeError, ValueError):
        return 0


class EmbodimentBus:
    """Hardware-agnostic SensoryFrame normalizer and safety-gated ActuatorIntent dispatcher."""

    _LOCK = threading.Lock()
    _DRIVERS_BY_ROOT: dict[Path, dict[str, EmbodimentActuatorDriver]] = {}
    _IN_MEMORY_ESTOP_BY_ROOT: dict[Path, tuple[bool, str]] = {}

    def __init__(
        self,
        runtime_root: Path,
        *,
        household_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self._root_key = self.runtime_root.resolve()
        self.mp_dir = self.runtime_root / "work" / "model-providers"
        self.state_file = self.mp_dir / "embodiment-bus-state.json"
        self._household_handler = household_handler

    def _drivers_unlocked(self) -> dict[str, EmbodimentActuatorDriver]:
        return self._DRIVERS_BY_ROOT.setdefault(self._root_key, {})

    def register_driver(self, driver: EmbodimentActuatorDriver) -> None:
        with self._LOCK:
            self._drivers_unlocked()[str(driver.driver_id)] = driver

    def unregister_driver(self, driver_id: str) -> None:
        with self._LOCK:
            self._drivers_unlocked().pop(str(driver_id), None)

    def clear_drivers(self) -> None:
        with self._LOCK:
            self._drivers_unlocked().clear()

    def _parse_state_doc(self, doc: Any) -> dict[str, Any]:
        if not isinstance(doc, Mapping):
            doc = {}
        return {
            "contract": "EvaEmbodimentBusState/v1",
            "emergency_stop_latched": bool(doc.get("emergency_stop_latched", False)),
            "emergency_stop_reason": str(doc.get("emergency_stop_reason") or ""),
            "updated_at": str(doc.get("updated_at") or ""),
            "frames_ingested": int(doc.get("frames_ingested") or 0),
            "intents_dispatched": int(doc.get("intents_dispatched") or 0),
        }

    def _read_state_under_file_lock(self) -> dict[str, Any]:
        if not self.state_file.is_file() or self.state_file.is_symlink():
            return self._parse_state_doc({})
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        return self._parse_state_doc(raw)

    def _read_state_locked(self) -> dict[str, Any]:
        with private_file_lock(self.state_file):
            return self._read_state_under_file_lock()

    def _mutate_state(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Atomically read-modify-write `embodiment-bus-state.json` under a single cross-process file lock."""
        ensure_private_dir(self.state_file.parent)
        with private_file_lock(self.state_file):
            st = self._read_state_under_file_lock()
            mutator(st)
            payload = (json.dumps(st, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            atomic_write_private_blob(self.state_file, payload)
            return st

    def engage_emergency_stop(self, reason: str = "owner_estop") -> dict[str, Any]:
        clean_reason = str(reason or "owner_estop").strip()[:160]
        with self._LOCK:
            self._IN_MEMORY_ESTOP_BY_ROOT[self._root_key] = (True, clean_reason)
            drivers = list(self._drivers_unlocked().values())
        try:
            with self._LOCK:
                self._mutate_state(
                    lambda st: st.update(
                        emergency_stop_latched=True,
                        emergency_stop_reason=clean_reason,
                        updated_at=_utc_iso(),
                    )
                )
        finally:
            for drv in drivers:
                try:
                    drv.emergency_stop()
                except Exception:
                    pass
        return {"ok": True, "emergency_stop_latched": True, "reason": clean_reason}

    def clear_emergency_stop(self) -> dict[str, Any]:
        if is_headless_ha_blocked(self.runtime_root):
            raise PermissionError("Noodstop kan niet worden vrijgegeven tijdens gast-/visitemodus.")
        with self._LOCK:
            self._mutate_state(
                lambda st: st.update(
                    emergency_stop_latched=False,
                    emergency_stop_reason="",
                    updated_at=_utc_iso(),
                )
            )
            self._IN_MEMORY_ESTOP_BY_ROOT.pop(self._root_key, None)
        return {"ok": True, "emergency_stop_latched": False}

    def status(self) -> dict[str, Any]:
        with self._LOCK:
            st = self._read_state_locked()
            mem_latched, mem_reason = self._IN_MEMORY_ESTOP_BY_ROOT.get(self._root_key, (False, ""))
            if mem_latched and not st["emergency_stop_latched"]:
                st["emergency_stop_latched"] = True
                st["emergency_stop_reason"] = mem_reason
            attached = [
                {"driver_id": d.driver_id, "supported_kinds": sorted(d.supported_kinds)}
                for d in self._drivers_unlocked().values()
            ]
        return {
            **st,
            "attached_physical_drivers": attached,
            "physical_embodiment_ready": len(attached) > 0 and not st["emergency_stop_latched"],
            "supported_sensory_sources": ["wall_screen", "doorbell_camera", "room_microphone", "mobile_pocket", "robot_chassis"],
            "supported_actuator_kinds": ["speech_output", "screen_card", "doorbell_chime_tts", "smart_home_entity", "robot_locomotion", "robot_neck_gaze"],
        }

    def ingest_voice_utterance(
        self,
        *,
        source_id: str,
        source_kind: SensorySourceKind,
        transcript: str,
        room_id: str = "woonkamer",
        speaker_match: Mapping[str, Any] | None = None,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        if is_pre_llm_secret_command(transcript):
            raise ValueError("pre-LLM vault commands must never enter SensoryFrame transcripts")
        sp_cand: dict[str, Any] | None = None
        if isinstance(speaker_match, Mapping):
            raw_status = str(speaker_match.get("status") or "")
            disp = str(speaker_match.get("display_name") or "").strip()
            sim_ppm = _safe_ppm(speaker_match.get("similarity_ppm"))
            if raw_status == "household_voice_candidate" and disp:
                sp_cand = {"status": "known_candidate", "person_label": disp[:120], "similarity_ppm": sim_ppm}
                raw_mid = str(speaker_match.get("member_id") or "").strip()
                if raw_mid:
                    sp_cand["member_id"] = sanitize_embodiment_id(raw_mid, fallback="member")[:80]
            elif raw_status == "unknown_voice":
                sp_cand = {"status": "unknown", "similarity_ppm": sim_ppm}
        frame = SensoryFrame(
            frame_id=f"sf_{uuid4().hex[:20]}",
            occurred_at=occurred_at or _utc_iso(),
            source_id=sanitize_embodiment_id(source_id, fallback="voice_source"),
            source_kind=source_kind,
            modality="audio_utterance",
            room_id=sanitize_embodiment_id(room_id, fallback="woonkamer"),
            transcript=transcript[:2400],
            speaker_candidate=sp_cand,
        ).to_contract_dict()
        return self.ingest_frame(frame)

    def ingest_camera_frame(
        self,
        *,
        source_id: str,
        source_kind: SensorySourceKind = "doorbell_camera",
        room_id: str = "voordeur",
        faces: Sequence[Mapping[str, Any]] | None = None,
        parcel_detected: bool = False,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        face_cands: list[dict[str, Any]] = []
        for f in (faces or [])[:8]:
            if not isinstance(f, Mapping):
                continue
            st_f = str(f.get("status") or "unknown")
            lbl = str(f.get("person_label") or f.get("person") or "").strip()
            sim = _safe_ppm(f.get("similarity_ppm"))
            if st_f == "known_candidate" and lbl:
                face_cands.append({"status": "known_candidate", "person_label": lbl[:120], "similarity_ppm": sim})
            else:
                face_cands.append({"status": "unknown", "similarity_ppm": sim})
        frame = SensoryFrame(
            frame_id=f"sf_{uuid4().hex[:20]}",
            occurred_at=occurred_at or _utc_iso(),
            source_id=sanitize_embodiment_id(source_id, fallback="doorbell_cam"),
            source_kind=source_kind,
            modality="camera_observation",
            room_id=sanitize_embodiment_id(room_id, fallback="voordeur"),
            face_candidates=tuple(face_cands),
            payload={"parcel_detected": bool(parcel_detected)},
        ).to_contract_dict()
        return self.ingest_frame(frame)

    def ingest_frame(self, raw_frame: Mapping[str, Any]) -> dict[str, Any]:
        normalized = normalize_sensory_frame(raw_frame)
        with self._LOCK:
            self._mutate_state(
                lambda st: st.update(
                    frames_ingested=int(st["frames_ingested"]) + 1,
                    updated_at=_utc_iso(),
                )
            )
        return normalized

    def dispatch_intent(self, raw_intent: ActuatorIntent | Mapping[str, Any]) -> dict[str, Any]:
        normalized = (
            raw_intent.to_contract_dict()
            if isinstance(raw_intent, ActuatorIntent)
            else normalize_actuator_intent(raw_intent)
        )
        kind = normalized["actuator_kind"]
        safety = normalized["safety_class"]

        with self._LOCK:
            st = self._read_state_locked()
            mem_latched, mem_reason = self._IN_MEMORY_ESTOP_BY_ROOT.get(self._root_key, (False, ""))
            estop = bool(st["emergency_stop_latched"]) or mem_latched
            estop_reason = st["emergency_stop_reason"] or mem_reason
            matched_driver = next((d for d in self._drivers_unlocked().values() if kind in d.supported_kinds), None)

        if safety == "physical_motion_gated" or normalized["requires_embodiment_driver"]:
            if estop:
                return {"ok": False, "status": "blocked_emergency_stop", "reason": estop_reason, "intent_id": normalized["intent_id"]}
            if is_headless_ha_blocked(self.runtime_root):
                return {"ok": False, "status": "blocked_privacy_shield", "intent_id": normalized["intent_id"]}
            if matched_driver is None:
                return {
                    "ok": False,
                    "status": "embodiment_driver_not_attached",
                    "intent_id": normalized["intent_id"],
                    "actuator_kind": kind,
                    "note_nl": "Geen fysiek robot-onderstel aangesloten; contract gevalideerd zonder hardwarebeweging.",
                }
            res = matched_driver.execute(normalized)
            self._record_dispatch()
            return {"ok": bool(res.get("ok", True)), "status": "executed_physical", "driver_id": matched_driver.driver_id, "intent_id": normalized["intent_id"], "result": res}

        if kind == "smart_home_entity" and is_headless_ha_blocked(self.runtime_root):
            return {"ok": False, "status": "blocked_privacy_shield", "intent_id": normalized["intent_id"]}

        if self._household_handler is not None:
            res_h = self._household_handler(normalized)
            self._record_dispatch()
            return {"ok": bool(res_h.get("ok", True)), "status": "executed_household", "intent_id": normalized["intent_id"], "result": res_h}

        self._record_dispatch()
        return {"ok": True, "status": "validated_household_intent", "intent_id": normalized["intent_id"], "actuator_kind": kind}

    def _record_dispatch(self) -> None:
        with self._LOCK:
            self._mutate_state(
                lambda st: st.update(
                    intents_dispatched=int(st["intents_dispatched"]) + 1,
                    updated_at=_utc_iso(),
                )
            )
