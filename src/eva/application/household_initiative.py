"""Explicit household-only context for initiative decisions.

Bindings identify an authorized device/audience, never a recognized person.
Current consent is checked by the host callback and the existing memory port.
"""
from __future__ import annotations

from eva.application.task_runtime import engine

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Protocol

from eva.application.memory import PresenceMemory, RecallCurrentFacts
from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
from eva.application.sensory import SensoryEvent


_SHARED_QUERY = (
    "Gebruik uitsluitend informatie die expliciet met dit huishouden is gedeeld "
    "voor een passende, nuttige bijdrage aan het gezamenlijke dagelijks leven. "
    "Privégesprekken, persoonlijke herinneringen en privétaken horen hier niet bij. "
    "Noem of suggereer ook niet dat zulke privé-informatie of privétaken bestaan."
)


@dataclass(frozen=True, slots=True)
class HouseholdInitiativeBinding:
    tenant_id: str
    installation_id: str
    household_id: str
    actor_id: str
    satellite_id: str
    device_id: str
    consent_operation_id: str
    policy_sha256: str

    def __post_init__(self) -> None:
        engine().shared_binding(self)

    def _consent_reference(self) -> HouseholdConsentReference:
        return HouseholdConsentReference(principal_id=self.actor_id,
            household_id=self.household_id, operation_id=self.consent_operation_id)

    def to_payload(self) -> dict[str, str]:
        return engine().shared_payload(self)

    def event(self, now: datetime) -> SensoryEvent:
        return engine().shared_event(globals(), self, now)

    def attention_event(self, now: datetime, reference: dict) -> SensoryEvent:
        return engine().shared_attention(globals(), self, now, reference)

    def observation_event(self, original: SensoryEvent) -> SensoryEvent:
        return engine().shared_observation(globals(), self, original)

    def matches_event(self, event: SensoryEvent) -> bool:
        try:
            return engine().shared_matches(globals(), self, event)
        except (ValueError, TypeError, KeyError, AttributeError):
            return False

    def recall_request(self, *, recall_id: str, now: datetime) -> RecallCurrentFacts:
        if (not isinstance(now, datetime) or now.tzinfo is None
                or now.utcoffset() != timedelta(0) or now.microsecond
                or not isinstance(recall_id, str) or not recall_id.strip() or len(recall_id) > 256):
            raise ValueError("household initiative recall requires an identity and whole-second UTC")
        return RecallCurrentFacts(
            recall_id=recall_id, tenant_id=self.tenant_id, installation_id=self.installation_id,
            principal_id=self.actor_id,
            audience=MemoryAudience.household(principal_id=self.actor_id,
                household_id=self.household_id, consent_ref=self._consent_reference()),
            conversation_id=(f"household:{self.household_id}:conversation:initiative:"
                             f"{self.policy_sha256}:{self.device_id}"),
            project_id=None, query_purpose="household_initiative_review",
            requested_valid_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            scope={"kind": "household", "household_id": self.household_id},
            subject_ids=(self.actor_id,), query_text=_SHARED_QUERY, maximum_facts=8,
        )


class HouseholdInitiativeMemoryPort(Protocol):
    def recall_for_presence(self, query: RecallCurrentFacts) -> PresenceMemory: ...


class HouseholdInitiativeContext:
    def __init__(self, binding: HouseholdInitiativeBinding, authorize: Callable[[], None]):
        if not isinstance(binding, HouseholdInitiativeBinding) or not callable(authorize):
            raise ValueError("household initiative context requires a binding and current authority")
        self.binding = binding
        self._authorize = authorize

    def __call__(self, event: SensoryEvent, now: datetime,
                 memory: HouseholdInitiativeMemoryPort) -> tuple[PresenceMemory, dict[str, str]]:
        return engine().shared_context(globals(), self, event, now, memory)
