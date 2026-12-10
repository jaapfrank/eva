"""Lightweight Living Entity Pulse compatibility facade (#101).

Retains the exact state/snapshot contract expected by `dashboard_cortex.py`,
`appliance_setup.py`, `optional_model_providers.py`, and `home_proprioception.py`
while removing legacy ODE/curiosity/Titans autonomy loops superseded by
`EvaHeartbeat`.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
import threading
from typing import Any


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else hi if v > hi else v


@dataclass(frozen=True, slots=True)
class HomeostaticDrives:
    energy: float = 0.84
    social_warmth: float = 0.78
    curiosity: float = 0.72
    household_harmony: float = 0.90
    anticipation: float = 0.50

    def to_dict(self) -> dict[str, float]:
        return {
            "energy": round(self.energy, 3),
            "social_warmth": round(self.social_warmth, 3),
            "curiosity": round(self.curiosity, 3),
            "household_harmony": round(self.household_harmony, 3),
            "anticipation": round(self.anticipation, 3),
        }


@dataclass(frozen=True, slots=True)
class ResidentMindState:
    principal_id: str
    display_name: str
    perceived_mood: str = "rustig in balans"
    perceived_energy: float = 0.78
    social_receptivity: float = 0.76
    current_context_hypothesis: str = ""
    open_care_threads: tuple[str, ...] = ()
    prediction_confidence: float = 0.85
    last_prediction_error: float = 0.04

    def to_dict(self) -> dict[str, Any]:
        return {
            "principal_id": self.principal_id,
            "display_name": self.display_name,
            "perceived_mood": self.perceived_mood,
            "perceived_energy": round(self.perceived_energy, 3),
            "social_receptivity": round(self.social_receptivity, 3),
            "current_context_hypothesis": self.current_context_hypothesis,
            "open_care_threads": list(self.open_care_threads),
            "prediction_confidence": round(self.prediction_confidence, 3),
            "last_prediction_error": round(self.last_prediction_error, 3),
        }


@dataclass(frozen=True, slots=True)
class JarvisStagedAction:
    action_id: str
    title_nl: str
    prepared_summary_nl: str
    why_now_nl: str
    confidence: float = 0.86
    status: str = "staged"

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "title_nl": self.title_nl,
            "prepared_summary_nl": self.prepared_summary_nl,
            "why_now_nl": self.why_now_nl,
            "confidence": round(self.confidence, 3),
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class LiquidOdeSummary:
    phase_velocity: float = 0.012
    mean_tau_seconds: float = 42.0
    native_c_active: bool = False


@dataclass(frozen=True, slots=True)
class SynapticMemorySummary:
    updates_count: int = 0
    last_surprise_score: float = 0.05
    status_nl: str = "Gekoppeld aan EvaHeartbeat & Hindsight"


@dataclass(frozen=True, slots=True)
class EntityPulseSnapshot:
    observed_at: str
    mood: str
    drives: HomeostaticDrives
    inner_monologue_nl: str
    planned_intent_nl: str
    residents: tuple[ResidentMindState, ...]
    jarvis_staged_actions: tuple[JarvisStagedAction, ...]
    liquid_ode: LiquidOdeSummary
    synaptic_memory: SynapticMemorySummary
    heartbeat_summary: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "observed_at": self.observed_at,
            "mood": self.mood,
            "drives": self.drives.to_dict(),
            "inner_monologue_nl": self.inner_monologue_nl,
            "planned_intent_nl": self.planned_intent_nl,
            "residents": [r.to_dict() for r in self.residents],
            "jarvis_staged_actions": [a.to_dict() for a in self.jarvis_staged_actions],
            "liquid_ode": {
                "phase_velocity": self.liquid_ode.phase_velocity,
                "mean_tau_seconds": self.liquid_ode.mean_tau_seconds,
                "native_c_active": self.liquid_ode.native_c_active,
            },
            "synaptic_memory": {
                "updates_count": self.synaptic_memory.updates_count,
                "last_surprise_score": self.synaptic_memory.last_surprise_score,
                "status_nl": self.synaptic_memory.status_nl,
            },
            "heartbeat": dict(self.heartbeat_summary),
        }


def _default_jarvis_actions() -> dict[str, JarvisStagedAction]:
    action = JarvisStagedAction(
        action_id="jarvis-heartbeat-check",
        title_nl="Dagritme & geplande herinneringen klaarzetten",
        prepared_summary_nl="EvaHeartbeat bewaakt timers, agenda-afspraken en meldingen met 0 tokens in rust.",
        why_now_nl="Gekoppeld aan de centrale hartslag zonder losse achtergrondlussen.",
        confidence=0.88,
        status="staged",
    )
    return {action.action_id: action}


class LivingEntityPulseEngine:
    """Minimal thread-safe compatibility facade for Cortex UI & Wizard stage summary."""

    _singleton_lock = threading.Lock()
    _singleton: LivingEntityPulseEngine | None = None

    def __init__(
        self,
        *,
        initial_drives: HomeostaticDrives | None = None,
        activation_threshold: float = 0.68,
        persist_path: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._drives = initial_drives or HomeostaticDrives()
        self._activation_threshold = float(activation_threshold)
        self._persist_path = persist_path
        self._mood = "warm_engaged"
        self._residents: dict[str, ResidentMindState] = {}
        self._jarvis_actions: dict[str, JarvisStagedAction] = _default_jarvis_actions()
        self._updates_count = 0
        self._last_surprise = 0.04
        self._last_monologue = "Rustig waakzaam via EvaHeartbeat."
        self._last_intent = "Wacht op een echt tijd-, mail-, agenda- of huis-signaal."

    @classmethod
    def get(cls) -> LivingEntityPulseEngine:
        with cls._singleton_lock:
            if cls._singleton is None:
                cls._singleton = cls()
            return cls._singleton

    def upsert_resident(self, resident: ResidentMindState) -> ResidentMindState:
        with self._lock:
            self._residents[resident.principal_id] = resident
            return resident

    def record_turn(
        self,
        *,
        principal_id: str,
        user_text: str = "",
        display_name: str = "",
        **_: Any,
    ) -> None:
        with self._lock:
            self._updates_count += 1
            self._mood = "warm_engaged"
            self._drives = replace(
                self._drives,
                social_warmth=_clamp(self._drives.social_warmth + 0.02),
                energy=_clamp(self._drives.energy - 0.005, 0.25, 1.0),
            )
            if principal_id and principal_id not in self._residents and display_name:
                self._residents[principal_id] = ResidentMindState(
                    principal_id=principal_id, display_name=display_name
                )
            if user_text:
                self._last_monologue = "In gesprek met gezin; kern en hartslag synchroon."

    def apply_sensory_stimulus(self, *, kind: str, intensity: float = 0.5, **_: Any) -> None:
        with self._lock:
            self._updates_count += 1
            delta = _clamp(float(intensity), 0.0, 1.0) * 0.06
            if kind == "provider_recovered":
                self._mood = "warm_engaged"
                self._drives = replace(self._drives, household_harmony=_clamp(self._drives.household_harmony + delta))
            else:
                self._drives = replace(self._drives, anticipation=_clamp(self._drives.anticipation + delta))

    def evolve(self, *, now: datetime | None = None, sensory_input: dict[str, float] | None = None) -> None:
        del now
        if not sensory_input:
            return
        with self._lock:
            arousal = float(sensory_input.get("arousal", 0.35))
            self._drives = replace(
                self._drives,
                anticipation=_clamp(0.7 * self._drives.anticipation + 0.3 * arousal),
            )

    def record_causal_event(self, *_: Any, **__: Any) -> None:
        with self._lock:
            self._updates_count += 1

    def record_resident_signal(
        self,
        *,
        principal_id: str,
        display_name: str = "Gezinslid",
        actual_receptivity: float = 0.6,
        observed_mood: str | None = None,
        context_hypothesis: str | None = None,
    ) -> ResidentMindState:
        with self._lock:
            existing = self._residents.get(principal_id) or ResidentMindState(
                principal_id=principal_id, display_name=display_name
            )
            updated = replace(
                existing,
                display_name=display_name or existing.display_name,
                social_receptivity=_clamp(float(actual_receptivity)),
                perceived_mood=observed_mood or existing.perceived_mood,
                current_context_hypothesis=context_hypothesis or existing.current_context_hypothesis,
            )
            self._residents[principal_id] = updated
            return updated

    def decide_jarvis_staged_action(self, action_id: str, *, decision: str = "confirm") -> JarvisStagedAction:
        status = "confirmed" if decision == "confirm" else "dismissed"
        with self._lock:
            existing = self._jarvis_actions.get(action_id)
            if existing is None:
                existing = JarvisStagedAction(
                    action_id=action_id,
                    title_nl="Voorbereide actie",
                    prepared_summary_nl="",
                    why_now_nl="",
                )
            updated = replace(existing, status=status)
            self._jarvis_actions[action_id] = updated
            return updated

    def run_sleep_consolidation(self, *_: Any, **__: Any) -> dict[str, Any]:
        with self._lock:
            self._mood = "resting_dreaming"
            self._drives = replace(self._drives, energy=_clamp(self._drives.energy + 0.08))
            return {"status": "ok", "updates_count": self._updates_count}

    def record_routine_observation(self, *_: Any, **__: Any) -> None:
        with self._lock:
            self._updates_count += 1

    def record_source_watch_event(self, *_: Any, **__: Any) -> None:
        with self._lock:
            self._updates_count += 1

    def manage_household_responsibility(self, *_: Any, **__: Any) -> None:
        with self._lock:
            self._updates_count += 1

    def snapshot(self, *, now: datetime | None = None) -> EntityPulseSnapshot:
        ts = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            return EntityPulseSnapshot(
                observed_at=ts,
                mood=self._mood,
                drives=self._drives,
                inner_monologue_nl=self._last_monologue,
                planned_intent_nl=self._last_intent,
                residents=tuple(self._residents.values()),
                jarvis_staged_actions=tuple(self._jarvis_actions.values()),
                liquid_ode=LiquidOdeSummary(),
                synaptic_memory=SynapticMemorySummary(
                    updates_count=self._updates_count,
                    last_surprise_score=self._last_surprise,
                ),
            )


__all__ = [
    "EntityPulseSnapshot",
    "HomeostaticDrives",
    "JarvisStagedAction",
    "LiquidOdeSummary",
    "LivingEntityPulseEngine",
    "ResidentMindState",
    "SynapticMemorySummary",
]
