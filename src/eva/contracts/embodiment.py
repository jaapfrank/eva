"""Canonical SensoryFrame -> Brain -> ActuatorIntent contracts for household & future embodiment (#196).

Decouples Eva Core from physical transport hardware: incoming audio, vision, presence, and
telemetry arrive as bounded `EvaSensoryFrame/v1` envelopes (where biometric matches are strictly
similarity candidates, never cryptographic authentication), and outgoing speech, screen cards,
smart-home actions, and future robot chassis movements (`LeRobot` / `Reachy` / `ROS2`) emit
bounded, safety-classified `EvaActuatorIntent/v1` envelopes.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Literal, Mapping

from eva.contracts.canonical_json import canonical_json_bytes

SensorySourceKind = Literal[
    "wall_screen",
    "doorbell_camera",
    "room_microphone",
    "mobile_pocket",
    "robot_chassis",
]

SensoryModality = Literal[
    "audio_utterance",
    "camera_observation",
    "presence_signal",
    "proximity_bump",
    "battery_telemetry",
]

ActuatorKind = Literal[
    "speech_output",
    "screen_card",
    "doorbell_chime_tts",
    "smart_home_entity",
    "robot_locomotion",
    "robot_neck_gaze",
]

ActuatorSafetyClass = Literal[
    "ambient",
    "bounded_household",
    "physical_motion_gated",
]

_VALID_SOURCE_KINDS = frozenset({"wall_screen", "doorbell_camera", "room_microphone", "mobile_pocket", "robot_chassis"})
_VALID_MODALITIES = frozenset({"audio_utterance", "camera_observation", "presence_signal", "proximity_bump", "battery_telemetry"})
_VALID_ACTUATOR_KINDS = frozenset({"speech_output", "screen_card", "doorbell_chime_tts", "smart_home_entity", "robot_locomotion", "robot_neck_gaze"})
_PHYSICAL_MOTION_KINDS = frozenset({"robot_locomotion", "robot_neck_gaze"})
_BLOCKED_ENTITY_PREFIXES = (
    "lock.",
    "alarm_control_panel.",
    "shell_command.",
    "command_line.",
    "python_script.",
    "script.",
)
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]{2,32}\.[a-z0-9_]{1,96}$")

MAX_LINEAR_VELOCITY_MM_S = 600
MAX_ANGULAR_VELOCITY_DEG_S = 90
MAX_MOTION_DURATION_MS = 10_000


def _require_tz_iso(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{field_name} must include an explicit timezone")
    return value


def _require_id(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"{field_name} is invalid")
    return value


def _validate_biometric_candidate(cand: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(cand, Mapping):
        raise ValueError(f"{label} candidate must be a mapping")
    allowed = {"status", "person_label", "member_id", "similarity_ppm"}
    if set(cand) - allowed:
        raise ValueError(f"{label} candidate has unsupported fields")
    status = cand.get("status")
    if status not in {"known_candidate", "unknown"}:
        raise ValueError(f"{label} candidate status is invalid")
    sim = cand.get("similarity_ppm")
    if sim is not None and (type(sim) is not int or not -1_000_000 <= sim <= 1_000_000):
        raise ValueError(f"{label} similarity_ppm must be an integer in [-1000000, 1000000]")
    if status == "known_candidate":
        pl = cand.get("person_label")
        if not isinstance(pl, str) or not pl.strip() or len(pl) > 120:
            raise ValueError(f"{label} known_candidate requires person_label")
        mid = cand.get("member_id")
        if mid is not None and (not isinstance(mid, str) or not _ID_RE.fullmatch(mid)):
            raise ValueError(f"{label} known_candidate member_id is invalid")
    else:
        if cand.get("person_label"):
            raise ValueError(f"{label} unknown candidate cannot carry person_label")
        if cand.get("member_id") is not None:
            raise ValueError(f"{label} unknown candidate cannot carry member_id")
    return {k: cand[k] for k in cand}


def normalize_sensory_frame(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize an `EvaSensoryFrame/v1` envelope."""
    if not isinstance(value, Mapping):
        raise ValueError("sensory frame must be a mapping")
    allowed = {
        "contract", "frame_id", "occurred_at", "source_id", "source_kind",
        "modality", "room_id", "transcript", "speaker_candidate",
        "face_candidates", "pose", "payload", "identity_is_not_authentication",
    }
    if set(value) - allowed or value.get("contract") != "EvaSensoryFrame/v1":
        raise ValueError("sensory frame contract envelope is invalid")
    if value.get("identity_is_not_authentication") is not True:
        raise ValueError("sensory frame must explicitly assert identity_is_not_authentication=True")
    frame_id = _require_id(value.get("frame_id"), field_name="frame_id")
    occurred_at = _require_tz_iso(value.get("occurred_at"), field_name="occurred_at")
    source_id = _require_id(value.get("source_id"), field_name="source_id")
    source_kind = value.get("source_kind")
    if source_kind not in _VALID_SOURCE_KINDS:
        raise ValueError("sensory frame source_kind is invalid")
    modality = value.get("modality")
    if modality not in _VALID_MODALITIES:
        raise ValueError("sensory frame modality is invalid")
    room_id = str(value.get("room_id") or "woonkamer").strip()
    if not _ID_RE.fullmatch(room_id):
        raise ValueError("sensory frame room_id is invalid")
    transcript = str(value.get("transcript") or "")
    if len(transcript) > 2400 or "\x00" in transcript:
        raise ValueError("sensory frame transcript exceeds bounds")

    out: dict[str, Any] = {
        "contract": "EvaSensoryFrame/v1",
        "frame_id": frame_id,
        "occurred_at": occurred_at,
        "source_id": source_id,
        "source_kind": source_kind,
        "modality": modality,
        "room_id": room_id,
        "transcript": transcript,
        "identity_is_not_authentication": True,
    }
    if value.get("speaker_candidate") is not None:
        out["speaker_candidate"] = _validate_biometric_candidate(value["speaker_candidate"], label="speaker")
    if value.get("face_candidates") is not None:
        faces = value["face_candidates"]
        if not isinstance(faces, list) or len(faces) > 8:
            raise ValueError("face_candidates must be a list of at most 8 candidates")
        out["face_candidates"] = [_validate_biometric_candidate(f, label="face") for f in faces]
    if value.get("pose") is not None:
        pose = value["pose"]
        if not isinstance(pose, Mapping) or set(pose) - {"x_mm", "y_mm", "yaw_deg"}:
            raise ValueError("sensory pose is invalid")
        for pk in ("x_mm", "y_mm", "yaw_deg"):
            pv = pose.get(pk, 0)
            if type(pv) is not int or not -1_000_000 <= pv <= 1_000_000:
                raise ValueError(f"sensory pose {pk} must be a bounded int")
        out["pose"] = {"x_mm": pose.get("x_mm", 0), "y_mm": pose.get("y_mm", 0), "yaw_deg": pose.get("yaw_deg", 0)}
    raw_payload = value.get("payload")
    out["payload"] = deepcopy(dict(raw_payload)) if isinstance(raw_payload, Mapping) else {}
    try:
        encoded = canonical_json_bytes(out)
    except (TypeError, ValueError) as exc:
        raise ValueError("sensory frame payload must be canonical-JSON serializable") from exc
    if len(encoded) > 8192:
        raise ValueError("sensory frame exceeds 8192-byte canonical bound")
    return out


def normalize_actuator_intent(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and safety-check an `EvaActuatorIntent/v1` envelope."""
    if not isinstance(value, Mapping):
        raise ValueError("actuator intent must be a mapping")
    allowed = {
        "contract", "intent_id", "created_at", "target_id", "actuator_kind",
        "action", "parameters", "safety_class", "requires_embodiment_driver",
    }
    if set(value) - allowed or value.get("contract") != "EvaActuatorIntent/v1":
        raise ValueError("actuator intent contract envelope is invalid")
    intent_id = _require_id(value.get("intent_id"), field_name="intent_id")
    created_at = _require_tz_iso(value.get("created_at"), field_name="created_at")
    target_id = _require_id(value.get("target_id"), field_name="target_id")
    kind = value.get("actuator_kind")
    if kind not in _VALID_ACTUATOR_KINDS:
        raise ValueError("actuator_kind is invalid")
    action = str(value.get("action") or "").strip()
    if not re.fullmatch(r"[a-z0-9_]{2,48}", action):
        raise ValueError("actuator action is invalid")
    safety = value.get("safety_class")
    if safety not in {"ambient", "bounded_household", "physical_motion_gated"}:
        raise ValueError("actuator safety_class is invalid")
    req_driver = value.get("requires_embodiment_driver")
    if type(req_driver) is not bool:
        raise ValueError("requires_embodiment_driver must be a boolean")

    params_in = value.get("parameters")
    if not isinstance(params_in, Mapping):
        raise ValueError("actuator parameters must be a mapping")
    params = deepcopy(dict(params_in))

    if kind in _PHYSICAL_MOTION_KINDS:
        if safety != "physical_motion_gated" or req_driver is not True:
            raise ValueError("physical robot actuator intents must be physical_motion_gated with requires_embodiment_driver=True")
        if kind == "robot_locomotion":
            if set(params) - {"linear_mm_s", "angular_deg_s", "duration_ms"}:
                raise ValueError("robot_locomotion has unsupported parameters")
            lin = params.get("linear_mm_s", 0)
            ang = params.get("angular_deg_s", 0)
            dur = params.get("duration_ms", 500)
            if type(lin) is not int or abs(lin) > MAX_LINEAR_VELOCITY_MM_S:
                raise ValueError("robot_locomotion linear_mm_s exceeds safety bound (±600 mm/s)")
            if type(ang) is not int or abs(ang) > MAX_ANGULAR_VELOCITY_DEG_S:
                raise ValueError("robot_locomotion angular_deg_s exceeds safety bound (±90 deg/s)")
            if type(dur) is not int or not 0 <= dur <= MAX_MOTION_DURATION_MS:
                raise ValueError("robot_locomotion duration_ms exceeds safety bound (0..10000 ms)")
        elif kind == "robot_neck_gaze":
            if set(params) - {"yaw_deg", "pitch_deg", "duration_ms"}:
                raise ValueError("robot_neck_gaze has unsupported parameters")
            yaw = params.get("yaw_deg", 0)
            pitch = params.get("pitch_deg", 0)
            if type(yaw) is not int or not -120 <= yaw <= 120:
                raise ValueError("robot_neck_gaze yaw_deg exceeds safety bound (±120 deg)")
            if type(pitch) is not int or not -45 <= pitch <= 45:
                raise ValueError("robot_neck_gaze pitch_deg exceeds safety bound (±45 deg)")
            if "duration_ms" in params:
                gaze_dur = params["duration_ms"]
                if type(gaze_dur) is not int or not 0 <= gaze_dur <= MAX_MOTION_DURATION_MS:
                    raise ValueError("robot_neck_gaze duration_ms exceeds safety bound (0..10000 ms)")
    elif kind == "smart_home_entity":
        norm_target = target_id.strip().lower()
        if not _ENTITY_ID_RE.fullmatch(norm_target) or norm_target.startswith(_BLOCKED_ENTITY_PREFIXES):
            raise ValueError("blocked or invalid smart_home_entity target_id")
        if "entity_id" in params and params["entity_id"] is not None:
            raw_ent = params["entity_id"]
            if not isinstance(raw_ent, str):
                raise ValueError("smart_home_entity entity_id parameter must be a string")
            norm_ent = raw_ent.strip().lower()
            if (
                not _ENTITY_ID_RE.fullmatch(norm_ent)
                or norm_ent.startswith(_BLOCKED_ENTITY_PREFIXES)
                or norm_ent != norm_target
            ):
                raise ValueError("blocked, mismatched, or invalid smart_home_entity parameter")
            params["entity_id"] = norm_ent
        target_id = norm_target

    out = {
        "contract": "EvaActuatorIntent/v1",
        "intent_id": intent_id,
        "created_at": created_at,
        "target_id": target_id,
        "actuator_kind": kind,
        "action": action,
        "parameters": params,
        "safety_class": safety,
        "requires_embodiment_driver": req_driver,
    }
    try:
        encoded = canonical_json_bytes(out)
    except (TypeError, ValueError) as exc:
        raise ValueError("actuator intent parameters must be canonical-JSON serializable") from exc
    if len(encoded) > 4096:
        raise ValueError("actuator intent exceeds 4096-byte canonical bound")
    return out


@dataclass(frozen=True, slots=True)
class SensoryFrame:
    frame_id: str
    occurred_at: str
    source_id: str
    source_kind: SensorySourceKind
    modality: SensoryModality
    room_id: str = "woonkamer"
    transcript: str = ""
    speaker_candidate: Mapping[str, Any] | None = None
    face_candidates: tuple[Mapping[str, Any], ...] | None = None
    pose: Mapping[str, int] | None = None
    payload: Mapping[str, Any] | None = None

    def to_contract_dict(self) -> dict[str, Any]:
        raw: dict[str, Any] = {
            "contract": "EvaSensoryFrame/v1",
            "frame_id": self.frame_id,
            "occurred_at": self.occurred_at,
            "source_id": self.source_id,
            "source_kind": self.source_kind,
            "modality": self.modality,
            "room_id": self.room_id,
            "transcript": self.transcript,
            "identity_is_not_authentication": True,
            "payload": dict(self.payload or {}),
        }
        if self.speaker_candidate is not None:
            raw["speaker_candidate"] = dict(self.speaker_candidate)
        if self.face_candidates is not None:
            raw["face_candidates"] = [dict(f) for f in self.face_candidates]
        if self.pose is not None:
            raw["pose"] = dict(self.pose)
        return normalize_sensory_frame(raw)


@dataclass(frozen=True, slots=True)
class ActuatorIntent:
    intent_id: str
    created_at: str
    target_id: str
    actuator_kind: ActuatorKind
    action: str
    parameters: Mapping[str, Any]
    safety_class: ActuatorSafetyClass = "ambient"
    requires_embodiment_driver: bool = False

    def to_contract_dict(self) -> dict[str, Any]:
        return normalize_actuator_intent({
            "contract": "EvaActuatorIntent/v1",
            "intent_id": self.intent_id,
            "created_at": self.created_at,
            "target_id": self.target_id,
            "actuator_kind": self.actuator_kind,
            "action": self.action,
            "parameters": dict(self.parameters),
            "safety_class": self.safety_class,
            "requires_embodiment_driver": self.requires_embodiment_driver,
        })
