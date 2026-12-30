"""Experience, current-memory, and Presence-context application boundary.

The application layer decides what a memory write means.  PostgreSQL owns the
transactional representation; model output and search ranking never acquire
write authority through this module.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from eva.contracts.base import JsonValue, validate_json_value
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.memory import (
    ExperienceSourceEvent,
    MemoryFact,
    MemoryRecall,
)
from eva.contracts.planning import ConfirmedFact
from eva.application.memory_audience import MemoryAudience
from eva.application.task_runtime import engine


_EMPTY_FACT_IDS_SHA256 = canonical_sha256([])


class MemoryAuthorityError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class InvalidMemoryAssertion(MemoryAuthorityError):
    def __init__(self, message: str) -> None:
        super().__init__("invalid_memory_assertion", message)


class CurrentMemoryConflict(MemoryAuthorityError):
    def __init__(self, message: str = "current memory changed concurrently") -> None:
        super().__init__("current_memory_conflict", message)


@dataclass(frozen=True, slots=True)
class ExpectedCurrentFact:
    fact_id: str
    revision: int

    def __post_init__(self) -> None:
        if not self.fact_id:
            raise ValueError("expected current fact ID is required")
        if self.revision < 1:
            raise ValueError("expected current revision must be positive")


@dataclass(frozen=True, slots=True)
class RememberFact:
    installation_id: str
    current_fact_id: str
    source_event: ExperienceSourceEvent
    fact: MemoryFact
    scope: dict[str, JsonValue]
    retention_policy_id: str
    committed_at: str
    expected_current: ExpectedCurrentFact | None = None


@dataclass(frozen=True, slots=True)
class MemoryWriteReceipt:
    disposition: str
    source_event_id: str
    fact_id: str
    current_fact_id: str
    current_revision: int


@dataclass(frozen=True, slots=True)
class RecallCurrentFacts:
    recall_id: str
    installation_id: str
    tenant_id: str
    principal_id: str
    audience: MemoryAudience
    conversation_id: str | None
    project_id: str | None
    query_purpose: str
    requested_valid_at: str
    scope: dict[str, JsonValue]
    subject_ids: tuple[str, ...]
    query_text: str
    projection_version: str = "postgres-simple-v1"
    candidate_fact_ids: tuple[str, ...] | None = None
    maximum_facts: int = 32
    allowed_privacy_classes: tuple[str, ...] = (
        "public",
        "internal",
        "confidential",
    )

    def __post_init__(self) -> None:
        engine().retention_query(self)

    def build_recall(
        self,
        *,
        projection_version: str,
        selected: list[Any] | None = None,
        excluded_reasons: dict[str, str] | None = None,
        created_at: str | None = None,
    ) -> MemoryRecall:
        """Validate ranked wire rows once, binding evidence to the exact query."""
        rows = [] if selected is None else selected
        return MemoryRecall(
            schema_version=1,
            contract="MemoryRecall/v1",
            recall_id=self.recall_id,
            query_purpose=self.query_purpose,
            tenant_id=self.tenant_id,
            principal_id=self.principal_id,
            conversation_id=self.conversation_id,
            project_id=self.project_id,
            requested_valid_at=self.requested_valid_at,
            admitted_fact_ids_sha256=(
                canonical_sha256(sorted(row["fact_id"] for row in rows))
                if rows else _EMPTY_FACT_IDS_SHA256
            ),
            selected=rows,
            excluded_reasons={} if excluded_reasons is None else excluded_reasons,
            projection_version=projection_version,
            scope_sha256=canonical_sha256(self.scope),
            created_at=self.requested_valid_at if created_at is None else created_at,
        )


@dataclass(frozen=True, slots=True)
class RecalledMemoryFact:
    fact: MemoryFact
    source_events: tuple[ExperienceSourceEvent, ...]
    ranking_reason: str


@dataclass(frozen=True, slots=True)
class PresenceMemory:
    recall: MemoryRecall
    confirmed_facts: tuple[ConfirmedFact, ...]
    style_mirror: str | None = None
    preference_hint: str | None = None

    def __post_init__(self) -> None:
        for value, limit in ((self.style_mirror, 4096), (self.preference_hint, 768)):
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > limit):
                raise ValueError("memory style mirror is invalid" if limit == 4096 else "invalid preference hint")


@dataclass(frozen=True, slots=True)
class ConversationMemoryDocument:
    """Stable conversation source retained by the selected memory engine."""

    tenant_id: str
    installation_id: str
    principal_id: str
    conversation_id: str
    document_id: str
    content: str
    occurred_at: str
    source_ref: str
    evidence_ref: str
    privacy_class: Literal["public", "internal", "confidential", "restricted"]
    trust: Literal[
        "direct_user",
        "verified_external",
        "host_policy",
        "model_inference_unconfirmed",
        "legacy_unverified",
    ]
    audience: MemoryAudience
    project_id: str | None = None
    retention_until: str | None = None
    retention_mode: Literal["immediate", "dream"] = "immediate"

    def __post_init__(self) -> None:
        engine().retention_document(self, False)


@dataclass(frozen=True, slots=True)
class MemoryRetentionReceipt:
    bank_id: str
    document_id: str
    content_sha256: str
    disposition: Literal["retained", "not_selected"] = "retained"
    selected_fact_count: int | None = None
    operation_id: str | None = None

    def __post_init__(self) -> None:
        engine().retention_receipt(self)


class SemanticMemoryProviderError(RuntimeError):
    """Provider-neutral failure at Eva's semantic-memory boundary."""


class SemanticMemoryProviderPort(Protocol):
    """Small replaceable boundary for recall, retain, and cold maintenance."""

    def health(self) -> None: ...

    def recall_for_presence(self, query: RecallCurrentFacts) -> PresenceMemory: ...

    def retain_conversation(
        self, document: ConversationMemoryDocument
    ) -> MemoryRetentionReceipt: ...

    def remove_conversation_document(
        self, *, bank_id: str, document_id: str, principal_sha256: str
    ) -> None: ...

    def maintain_person_scope(
        self, tenant_id: str, installation_id: str, principal_id: str
    ) -> object: ...


class MemoryStorageAdmissionPort(Protocol):
    """Minimum result needed from a durable memory-storage admission."""

    admitted: bool
    retention_until: str | None
    reason: str


class ConversationMemoryStorageBudgetPort(Protocol):
    """Provider-neutral budget boundary used before a semantic-memory write."""

    def admit_memory(
        self, document: ConversationMemoryDocument, *, now: datetime
    ) -> MemoryStorageAdmissionPort: ...

    def mark_retained(
        self,
        document: ConversationMemoryDocument,
        receipt: MemoryRetentionReceipt,
        *,
        now: datetime,
    ) -> object: ...


class BudgetedConversationMemoryWriter:
    """The only direct semantic-memory writer exposed to runtime producers.

    The raw provider deliberately has ``retain_conversation`` while this writer
    exposes ``retain_bounded``.  Producers cannot accidentally satisfy this
    boundary by receiving Hindsight directly.
    """

    def __init__(
        self,
        memory: SemanticMemoryProviderPort,
        budget: ConversationMemoryStorageBudgetPort | None,
    ) -> None:
        self._memory = memory
        self._budget = budget

    @staticmethod
    def _require_now(now: datetime) -> datetime:
        if now.tzinfo is None or now.utcoffset() != UTC.utcoffset(now):
            raise ValueError("memory writer time must be timezone-aware UTC")
        if now.microsecond:
            raise ValueError("memory writer time must use whole seconds")
        return now

    def retain_bounded(
        self, document: ConversationMemoryDocument, *, now: datetime
    ) -> MemoryRetentionReceipt:
        now = self._require_now(now)
        if self._budget is None:
            return self._memory.retain_conversation(document)
        admission = self._budget.admit_memory(document, now=now)
        if not admission.admitted:
            raise ValueError(f"memory storage blocked: {admission.reason}")
        if admission.retention_until is None:
            raise RuntimeError("memory storage admission lacks a retention deadline")
        admitted = replace(document, retention_until=admission.retention_until)
        receipt = self._memory.retain_conversation(admitted)
        self._budget.mark_retained(admitted, receipt, now=now)
        return receipt


class MemoryRepository(Protocol):
    def remember(self, command: RememberFact) -> MemoryWriteReceipt: ...

    def recall_current(
        self, query: RecallCurrentFacts
    ) -> tuple[RecalledMemoryFact, ...]: ...


class MemoryAuthority:
    """Host-owned memory semantics over a caller-supplied durable repository."""

    def __init__(self, repository: MemoryRepository) -> None:
        self._repository = repository

    def remember(self, command: RememberFact) -> MemoryWriteReceipt:
        validate_json_value(command.scope)
        engine().validate_memory_write(command)
        return self._repository.remember(command)

    def recall_for_presence(self, query: RecallCurrentFacts) -> PresenceMemory:
        validate_json_value(query.scope)
        _, selected, confirmed = engine().recollect_memory(self._repository, query)
        recall = query.build_recall(projection_version=query.projection_version, selected=selected)
        return PresenceMemory(recall=recall, confirmed_facts=confirmed)


__all__ = [
    "ConversationMemoryDocument",
    "BudgetedConversationMemoryWriter",
    "ConversationMemoryStorageBudgetPort",
    "CurrentMemoryConflict",
    "ExpectedCurrentFact",
    "InvalidMemoryAssertion",
    "MemoryAuthority",
    "MemoryAuthorityError",
    "MemoryRepository",
    "MemoryRetentionReceipt",
    "MemoryStorageAdmissionPort",
    "MemoryWriteReceipt",
    "PresenceMemory",
    "RecallCurrentFacts",
    "RecalledMemoryFact",
    "RememberFact",
    "SemanticMemoryProviderError",
    "SemanticMemoryProviderPort",
]
