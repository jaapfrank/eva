"""Deterministic resident attention boundaries around Eva's free-will model.

The policy decides eligibility, repetition and quiet-hour boundaries. It never
writes resident-facing prose: eligible events still go through Eva's model so
her expression remains contextual and human.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
import math
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from eva.application.sensory import SensoryEvent
from eva.application.task_runtime import engine


@dataclass(frozen=True, slots=True)
class NextAttention:
    """A model-selected future review; never an action or delivery permission."""
    at: datetime
    reason: str
    source_event_id: str | None = None

    def __post_init__(self):
        from eva.contracts.timestamps import require_utc_second
        if not isinstance(self.at, datetime):
            raise ValueError("next attention requires a UTC datetime")
        require_utc_second(self.at, "next attention")
        if not isinstance(self.reason, str) or not self.reason.strip() or len(self.reason) > 400:
            raise ValueError("next attention reason is invalid")
        if self.source_event_id is not None and (not isinstance(self.source_event_id, str)
                or not self.source_event_id.strip() or len(self.source_event_id) > 240):
            raise ValueError("next attention source reference is invalid")

    def to_payload(self):
        from eva.contracts.timestamps import format_required_utc_timestamp
        return {"at": format_required_utc_timestamp(self.at), "reason": self.reason,
                **({"source_event_id": self.source_event_id} if self.source_event_id is not None else {})}

    @classmethod
    def from_payload(cls, value):
        from eva.contracts.timestamps import parse_utc_timestamp
        if not isinstance(value, dict) or not {"at", "reason"} <= set(value) <= {"at", "reason", "source_event_id"}:
            raise ValueError("next attention fields are invalid")
        if not isinstance(value["at"], str):
            raise ValueError("next attention time must be a UTC timestamp")
        at = parse_utc_timestamp(value["at"])
        if at.strftime("%Y-%m-%dT%H:%M:%SZ") != value["at"]:
            raise ValueError("next attention time must be canonical UTC")
        return cls(at, value["reason"], value.get("source_event_id"))


def validate_attention_source_watch(value, *, decided_at: datetime, observed_at: datetime):
    """Validate retained selection metadata, never current source authority."""
    return engine().attention_source_watch(value, decided_at, observed_at)


AttentionDisposition = Literal["silence", "model"]


@dataclass(frozen=True, slots=True)
class ResidentTemperatureRule:
    rule_id: str
    outside_entity_id: str
    inside_entity_id: str
    colder_by_celsius: float
    reset_margin_celsius: float

    def __post_init__(self) -> None:
        if not self.rule_id.strip() or len(self.rule_id) > 120:
            raise ValueError("resident temperature rule id is invalid")
        for entity_id in (self.outside_entity_id, self.inside_entity_id):
            if not entity_id.startswith("sensor.") or len(entity_id) > 255:
                raise ValueError("resident temperature entity is invalid")
        if not 0.5 <= self.colder_by_celsius <= 30:
            raise ValueError("resident temperature threshold is invalid")
        if not 0.1 <= self.reset_margin_celsius < self.colder_by_celsius:
            raise ValueError("resident temperature reset margin is invalid")


@dataclass(frozen=True, slots=True)
class ResidentAttentionPolicy:
    timezone_name: str
    quiet_start: time
    quiet_end: time
    notification_budget_per_day: int
    urgent_device_classes: tuple[str, ...]
    camera_incident_entities: tuple[str, ...] = ()
    camera_coalesce_seconds: int = 120
    temperature_rule: ResidentTemperatureRule | None = None

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError as error:
            raise ValueError("resident attention timezone is invalid") from error
        if self.quiet_start.tzinfo is not None or self.quiet_end.tzinfo is not None:
            raise ValueError("resident quiet-hour clock values must be local")
        if not 1 <= self.notification_budget_per_day <= 32:
            raise ValueError("resident notification budget is invalid")
        if not self.urgent_device_classes or any(
            not item.isidentifier() for item in self.urgent_device_classes
        ):
            raise ValueError("resident urgent device classes are invalid")
        if len(set(self.urgent_device_classes)) != len(self.urgent_device_classes):
            raise ValueError("resident urgent device classes contain duplicates")
        if len(self.camera_incident_entities) > 32 or any(
            not item.startswith("binary_sensor.") or len(item) > 255
            for item in self.camera_incident_entities
        ):
            raise ValueError("resident camera incident entities are invalid")
        if len(set(self.camera_incident_entities)) != len(
            self.camera_incident_entities
        ):
            raise ValueError("resident camera incident entities contain duplicates")
        if not 15 <= self.camera_coalesce_seconds <= 900:
            raise ValueError("resident camera coalesce window is invalid")


@dataclass(frozen=True, slots=True)
class ResidentAttentionState:
    temperature_values: tuple[tuple[str, float], ...] = ()
    temperature_latched: bool = False
    camera_cluster_started_at: datetime | None = None

    def __post_init__(self) -> None:
        if len(self.temperature_values) > 2:
            raise ValueError("resident temperature state is too large")
        if any(
            not key.startswith("sensor.")
            or not math.isfinite(value)
            or isinstance(value, bool)
            for key, value in self.temperature_values
        ):
            raise ValueError("resident temperature state is invalid")
        if self.camera_cluster_started_at is not None and (
            self.camera_cluster_started_at.tzinfo is None
        ):
            raise ValueError("resident camera cluster timestamp is naive")


@dataclass(frozen=True, slots=True)
class ResidentAttentionDecision:
    disposition: AttentionDisposition
    reason: str
    urgency_floor: int
    next_state: ResidentAttentionState
    policy_rule: str

    def __post_init__(self) -> None:
        if self.disposition not in {"silence", "model"}:
            raise ValueError("resident attention disposition is invalid")
        if not self.reason.strip() or len(self.reason) > 600:
            raise ValueError("resident attention reason is invalid")
        if not 0 <= self.urgency_floor <= 3:
            raise ValueError("resident attention urgency is invalid")
        if self.disposition == "silence" and self.urgency_floor != 0:
            raise ValueError("silent resident attention cannot require urgency")
        if not self.policy_rule.strip() or len(self.policy_rule) > 120:
            raise ValueError("resident attention rule is invalid")


def evaluate_resident_attention(
    event: SensoryEvent,
    policy: ResidentAttentionPolicy,
    state: ResidentAttentionState,
    *,
    notifications_delivered_today: int,
) -> ResidentAttentionDecision | None:
    """Return a host boundary or ``None`` when Eva may judge the event freely."""

    return engine().resident_attention(event, policy, state, notifications_delivered_today)


def _inside_quiet_hours(value: time, start: time, end: time) -> bool:
    return engine().attention_quiet_hours(value, start, end)


__all__ = [
    "ResidentAttentionDecision",
    "ResidentAttentionPolicy",
    "ResidentAttentionState",
    "ResidentTemperatureRule",
    "evaluate_resident_attention",
]


def validate_attention_reference(value, *, prefix):
    """Validate bounded host provenance without treating an old signal as current."""
    return engine().attention_reference(value, prefix)
