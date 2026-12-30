"""Language-neutral contracts for one bounded parent-to-worker handoff."""

from __future__ import annotations

import hashlib
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from eva.contracts import base
from eva.contracts.base import (
    Identifier,
    NaturalText,
    PositiveInt32,
    Sha256,
    Timestamp,
    Version1Contract,
)
from eva.contracts.canonical_json import canonical_sha256


class DelegatedWorkError(RuntimeError):
    """The durable handoff differs from its closed state machine."""


class _DelegatedContract(Version1Contract):
    def to_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json")

    @classmethod
    def from_payload(cls, raw: object) -> Self:
        return cls.model_validate(raw)


WorkerName = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=32,
        pattern=r"^[a-z][a-z0-9_-]{0,31}$",
    ),
]


class DelegatedWorkGrant(_DelegatedContract):
    """The complete derived authority of one child; no ambient inheritance."""

    contract: Literal["DelegatedWorkGrant/v1"]
    context_refs: list[Identifier] = Field(max_length=32)
    capability_ids: list[Identifier] = Field(max_length=16)
    workspace_ref: Identifier | None
    child_network_access: bool
    maximum_model_runs: Literal[1] = 1
    maximum_completed_model_responses: Literal[1] = 1
    maximum_input_tokens: int = Field(ge=1, le=100_000)
    maximum_output_tokens: int = Field(ge=1, le=100_000)
    maximum_total_tokens: int = Field(ge=1, le=200_000)
    maximum_cost_usd_micros: int = Field(ge=0, le=1_000_000_000)
    timeout_seconds: int = Field(ge=1, le=300)
    maximum_claims_before_call_start: int = Field(ge=1, le=3)
    delegation_depth: Literal[1]

    def _validate_token_budget(self, label: str) -> None:
        if self.maximum_total_tokens < max(self.maximum_input_tokens, self.maximum_output_tokens):
            raise ValueError(f"{label} total token budget is invalid")

    @model_validator(mode="after")
    def _first_slice_is_explicitly_isolated(self) -> DelegatedWorkGrant:
        if len(set(self.context_refs)) != len(self.context_refs):
            raise ValueError("delegated work context references must be unique")
        if len(set(self.capability_ids)) != len(self.capability_ids):
            raise ValueError("delegated work capabilities must be unique")
        self._validate_token_budget("delegated work")
        if (
            self.context_refs
            or self.capability_ids
            or self.workspace_ref is not None
            or self.child_network_access
        ):
            raise ValueError(
                "delegated work v1 is explicitly context-, tool-, workspace- and network-free"
            )
        return self


class DelegatedWorkSpec(_DelegatedContract):
    """One private child task bound to its parent and exact released worker."""

    contract: Literal["DelegatedWork/v1"]
    work_id: Identifier
    episode_id: Identifier
    generation: PositiveInt32
    parent_task_id: Identifier
    owner_principal_id: Identifier
    principal_binding_id: Identifier
    audience: Literal["private"]
    worker_name: WorkerName
    worker_profile_id: Identifier
    worker_profile_release_sha256: Sha256
    task: NaturalText
    model_profile_id: Identifier
    model_profile_release_sha256: Sha256
    worker_program_sha256: Sha256
    engine_release_sha256: Sha256
    output_schema_sha256: Sha256
    grant: DelegatedWorkGrant
    created_at: Timestamp
    deadline: Timestamp

    @model_validator(mode="after")
    def _closed_task_and_time_bounds(self) -> DelegatedWorkSpec:
        if len(self.task.encode("utf-8")) > 16_384:
            raise ValueError("delegated work task exceeds 16,384 UTF-8 bytes")
        if self.deadline <= self.created_at:
            raise ValueError("delegated work deadline must follow creation")
        return self

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.to_payload())


class DelegatedResearchGrant(DelegatedWorkGrant):
    """Explicit v2 authority: one existing public research tool, no ambient context."""

    contract: Literal["DelegatedResearchGrant/v2"]
    schema_version: Literal[2]
    maximum_tool_calls: int = Field(ge=1, le=16)

    @model_validator(mode="after")
    def _first_slice_is_explicitly_isolated(self) -> DelegatedResearchGrant:
        if (self.context_refs or self.workspace_ref is not None or self.child_network_access
                or self.capability_ids != ["research.public_sources"]):
            raise ValueError("research grant only permits the host public research tool")
        self._validate_token_budget("research")
        return self


class PublicResearchRequest(_DelegatedContract):
    """The explicit public query; never inherit a conversation or private memory."""

    contract: Literal["PublicResearchRequest/v1"]
    question: str = Field(min_length=1, max_length=2000)
    title: str = Field(min_length=1, max_length=200)
    options: list[Annotated[str, StringConstraints(min_length=1, max_length=120)]] = Field(min_length=1, max_length=5)
    research_mode: Literal["topic", "comparison"]
    public_review: Literal["public_unlinked"]

    def arguments(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude={"contract", "schema_version"})


class DelegatedResearchSpec(DelegatedWorkSpec):
    """Versioned research work on the same durable lifecycle as tool-free v1."""

    contract: Literal["DelegatedResearchWork/v2"]
    schema_version: Literal[2]
    grant: DelegatedResearchGrant
    research: PublicResearchRequest

    @model_validator(mode="after")
    def _bind_public_question(self) -> DelegatedResearchSpec:
        if self.task != self.research.question:
            raise ValueError("research task must equal its admitted public question")
        return self


class HouseholdWorkOrigin(_DelegatedContract):
    """Immutable, server-admitted household origin; the sponsor is not the speaker."""
    contract: Literal["HouseholdWorkOrigin/v1"]
    tenant_id: Identifier
    installation_id: Identifier
    household_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
    actor_id: Identifier
    satellite_id: str = Field(pattern=r"^assist_satellite\.[a-z0-9_]{1,183}$")
    device_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    consent_operation_id: Identifier
    household_policy_id: Identifier
    household_policy_sha256: Sha256
    research_policy_id: Identifier
    research_policy_sha256: Sha256
    session_id: Identifier
    session_generation: Literal[1] = 1
    conversation_id: Identifier
    message_id: Identifier
    received_at: Timestamp

    @model_validator(mode="after")
    def _scope(self):
        from uuid import UUID
        if (self.actor_id != "household-device:" + self.device_id
                or str(UUID(self.session_id)) != self.session_id
                or not self.conversation_id.startswith("household:" + self.household_id + ":conversation:")
                or not self.message_id.startswith(self.conversation_id + ":request:")
                or not self.consent_operation_id.startswith("household-consent:")):
            raise ValueError("household work origin differs from its device/session")
        return self

    def destination(self):
        return {key: getattr(self, key) for key in (
            "tenant_id", "installation_id", "household_id", "actor_id", "satellite_id",
            "device_id", "session_id", "session_generation", "conversation_id",
            "consent_operation_id", "household_policy_sha256", "research_policy_sha256")}

    def _within_window(self, work: DelegatedWorkSpec) -> bool:
        from datetime import timedelta

        from eva.contracts.timestamps import parse_utc_timestamp

        return (parse_utc_timestamp(work.deadline) <= parse_utc_timestamp(work.created_at) + timedelta(minutes=5)
                and work.created_at >= self.received_at)

    def _matches_work(self, work: DelegatedWorkSpec, namespace: str, destination_sha256: str) -> bool:
        from uuid import NAMESPACE_URL, uuid5

        destination = self.destination()
        episode = uuid5(NAMESPACE_URL, namespace + ":" + canonical_sha256(destination))
        binding = canonical_sha256({"origin": destination, "work_id": work.work_id, "generation": work.generation})
        return work.episode_id == str(episode) and destination_sha256 == binding


class DelegatedHouseholdResearchSpec(DelegatedResearchSpec):
    """Explicit v3 research, never a private task relabeled by a destination."""
    contract: Literal["DelegatedHouseholdResearchWork/v3"]
    schema_version: Literal[3]
    audience: Literal["household"]
    origin: HouseholdWorkOrigin
    destination_sha256: Sha256

    @model_validator(mode="after")
    def _household_binding(self):
        if not self.origin._within_window(self):
            raise ValueError("household deadline or original receipt differs")
        if (not self.origin._matches_work(self, "household-public-research", self.destination_sha256)
                or (self.generation == 1 and self.created_at != self.origin.received_at)):
            raise ValueError("household task origin/episode/destination binding differs")
        return self


def load_delegated_work_spec(raw: object) -> DelegatedWorkSpec:
    contract = raw.get("contract") if isinstance(raw, dict) else None
    if contract == "DelegatedInitiativeDigitalWork/v1":
        from .delegated_digital_work import DelegatedInitiativeDigitalWorkSpec
        return DelegatedInitiativeDigitalWorkSpec.model_validate(raw)
    if contract == "DelegatedHouseholdDigitalWork/v1":
        from .delegated_digital_work import DelegatedHouseholdDigitalWorkSpec
        return DelegatedHouseholdDigitalWorkSpec.model_validate(raw)
    if contract == "DelegatedDigitalWork/v4":
        from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
        return DelegatedDigitalWorkSpec.model_validate(raw)
    if contract == "DelegatedHouseholdResearchWork/v3":
        return DelegatedHouseholdResearchSpec.model_validate(raw)
    if contract == "DelegatedResearchWork/v2":
        return DelegatedResearchSpec.model_validate(raw)
    return DelegatedWorkSpec.model_validate(raw)


class DelegatedWorkUsage(_DelegatedContract):
    """Portable counters with explicit completeness; unknown is never zero."""

    contract: Literal["DelegatedWorkUsage/v1"]
    measurement: base.UsageMeasurement
    completed_model_responses: int | None = Field(default=None, ge=0, le=1_000)
    tool_calls: int | None = Field(default=None, ge=0, le=1_000)
    input_tokens: base.UsageInputTokens = None
    output_tokens: base.UsageOutputTokens = None
    total_tokens: base.UsageTotalTokens = None
    cost_usd_micros: base.UsageCostMicros = None

    @model_validator(mode="after")
    def _measurement_is_honest(self) -> DelegatedWorkUsage:
        base.validate_usage_counters(
            "delegated work", self.measurement, self.input_tokens, self.output_tokens,
            self.total_tokens, self.cost_usd_micros, self.completed_model_responses, self.tool_calls,
        )
        return self

    @classmethod
    def unmeasured(cls) -> DelegatedWorkUsage:
        return cls(
            contract="DelegatedWorkUsage/v1",
            schema_version=1,
            measurement="unmeasured",
        )


class DelegatedWorkResult(_DelegatedContract):
    contract: Literal["DelegatedWorkResult/v1"]
    work_id: Identifier
    call_id: Identifier
    output: NaturalText
    output_sha256: Sha256
    spec_sha256: Sha256
    usage: DelegatedWorkUsage
    completed_at: Timestamp

    def _validate_output(self, label: str) -> None:
        output = self.output.encode("utf-8")
        if len(output) > 65_536:
            raise ValueError(f"{label} output exceeds 65,536 UTF-8 bytes")
        if self.output_sha256 != hashlib.sha256(output).hexdigest():
            raise ValueError(f"{label} output hash differs")

    @model_validator(mode="after")
    def _bind_success_output_and_usage(self) -> DelegatedWorkResult:
        self._validate_output("delegated work")
        if self.usage.measurement != "measured":
            raise ValueError("successful delegated work usage must be measured")
        if self.usage.completed_model_responses != 1:
            raise ValueError("successful delegated work must report one model response")
        return self


def load_delegated_work_result(raw: object) -> DelegatedWorkResult:
    if isinstance(raw, dict) and raw.get("contract") == "DelegatedDigitalWorkResult/v4":
        from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
        return DelegatedDigitalWorkResult.model_validate(raw)
    return DelegatedWorkResult.model_validate(raw)


__all__ = [
    "DelegatedWorkError",
    "DelegatedWorkGrant",
    "DelegatedWorkResult",
    "load_delegated_work_result",
    "DelegatedWorkSpec",
    "DelegatedWorkUsage",
]
