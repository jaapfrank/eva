"""Experience, current-memory, and Presence-context application boundary.

The application layer decides what a memory write means.  PostgreSQL owns the
transactional representation; model output and search ranking never acquire
write authority through this module.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
import re
from typing import Literal, Protocol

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
        if self.audience.principal_id != self.principal_id:
            raise ValueError("memory recall audience principal differs")
        if self.audience.kind == "household":
            prefix = f"household:{self.audience.household_id}:conversation:"
            if (self.scope != {"kind": "household", "household_id": self.audience.household_id}
                    or not isinstance(self.conversation_id, str)
                    or not self.conversation_id.startswith(prefix)
                    or not self.conversation_id.removeprefix(prefix)
                    or self.project_id is not None):
                raise ValueError("household recall is not bound to its audience")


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
        required = (
            self.tenant_id,
            self.installation_id,
            self.principal_id,
            self.conversation_id,
            self.document_id,
            self.source_ref,
            self.evidence_ref,
        )
        if not all(required):
            raise ValueError("memory document identifiers are required")
        if self.audience.principal_id != self.principal_id:
            raise ValueError("memory document audience author differs")
        if self.retention_mode not in {"immediate", "dream"}:
            raise ValueError("memory document retention mode is invalid")
        if self.retention_mode == "dream" and (
            self.audience.kind != "private_person" or self.trust != "direct_user"
            or self.project_id is not None
            or self.document_id != f"{self.conversation_id}:exchange:{self.source_ref}"
        ):
            raise ValueError("dream memory requires an ordinary private source exchange")
        if self.audience.kind == "household":
            prefix = f"household:{self.audience.household_id}:conversation:"
            if (not self.conversation_id.startswith(prefix)
                    or not self.conversation_id.removeprefix(prefix)
                    or not all(ref.startswith(self.conversation_id + ":")
                               for ref in (self.document_id, self.source_ref, self.evidence_ref))
                    or self.project_id is not None):
                raise ValueError("household memory document has cross-scope provenance")
        if not self.content.strip():
            raise ValueError("memory document content is required")
        if self.project_id is not None and (
            not self.project_id.strip() or len(self.project_id) > 200
        ):
            raise ValueError("memory document project ID is invalid")
        if len(self.content.encode("utf-8")) > 1_048_576:
            raise ValueError("memory document exceeds one MiB")
        if self.privacy_class not in {
            "public",
            "internal",
            "confidential",
            "restricted",
        }:
            raise ValueError("memory document privacy class is invalid")
        if self.trust not in {
            "direct_user",
            "verified_external",
            "host_policy",
            "model_inference_unconfirmed",
            "legacy_unverified",
        }:
            raise ValueError("memory document trust is invalid")
        try:
            occurred_at = datetime.strptime(self.occurred_at, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as error:
            raise ValueError(
                "memory document timestamp must be canonical UTC"
            ) from error
        if self.retention_until is not None:
            try:
                retention_until = datetime.strptime(
                    self.retention_until, "%Y-%m-%dT%H:%M:%SZ"
                )
            except ValueError as error:
                raise ValueError(
                    "memory document retention deadline must be canonical UTC"
                ) from error
            if retention_until < occurred_at:
                raise ValueError(
                    "memory document retention deadline precedes its source"
                )


@dataclass(frozen=True, slots=True)
class MemoryRetentionReceipt:
    bank_id: str
    document_id: str
    content_sha256: str
    disposition: Literal["retained", "not_selected"] = "retained"
    selected_fact_count: int | None = None
    operation_id: str | None = None

    def __post_init__(self) -> None:
        if any(
            not isinstance(value, str) or not value.strip() or len(value) > 512
            for value in (self.bank_id, self.document_id)
        ):
            raise ValueError("memory retention receipt identifiers are invalid")
        if not re.fullmatch(r"[0-9a-f]{64}", self.content_sha256):
            raise ValueError("memory retention receipt content hash is invalid")
        if self.disposition not in {"retained", "not_selected"}:
            raise ValueError("memory retention receipt disposition is invalid")
        if self.selected_fact_count is not None and (
            type(self.selected_fact_count) is not int or self.selected_fact_count < 0
        ):
            raise ValueError("memory retention selected fact count is invalid")
        if self.operation_id is not None and (
            not isinstance(self.operation_id, str) or not self.operation_id.strip()
            or len(self.operation_id) > 512
        ):
            raise ValueError("memory retention operation identity is invalid")
        if self.disposition == "not_selected" and (
            self.selected_fact_count != 0 or self.operation_id is None
        ):
            raise ValueError("unselected memory requires an exact zero selection operation")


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
        seen_fact_ids, selected, confirmed = engine().recollect_memory(self._repository, query)
        admitted_fact_ids = sorted(seen_fact_ids)
        scope_sha256 = canonical_sha256(query.scope)
        recall = MemoryRecall(
            schema_version=1,
            contract="MemoryRecall/v1",
            recall_id=query.recall_id,
            query_purpose=query.query_purpose,
            tenant_id=query.tenant_id,
            principal_id=query.principal_id,
            conversation_id=query.conversation_id,
            project_id=query.project_id,
            requested_valid_at=query.requested_valid_at,
            admitted_fact_ids_sha256=canonical_sha256(admitted_fact_ids),
            selected=selected,
            excluded_reasons={},
            projection_version=query.projection_version,
            scope_sha256=scope_sha256,
            created_at=query.requested_valid_at,
        )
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
