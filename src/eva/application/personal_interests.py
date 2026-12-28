"""Crash-resumable cold-path exploration of Eva's self-chosen interests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
from typing import Generic, Protocol, TypeVar

from eva.application import task_runtime
from eva.application.memory import ConversationMemoryDocument
from eva.application.memory_audience import MemoryAudience


@dataclass(frozen=True, slots=True)
class PersonalInterestClaim:
    tenant_id: str
    installation_id: str
    principal_id: str
    conversation_id: str
    source_message_id: str
    intent_id: str
    thread_id: str
    title: str
    motivation: str
    question: str
    occurred_at: str
    revision: int
    execution_mode: str = "private_prototype"
    followup_source: dict | None = None


@dataclass(frozen=True, slots=True)
class PersonalInterestExploration:
    text: str
    provider: str

    def __post_init__(self) -> None:
        if not self.text.strip() or not self.provider.strip():
            raise ValueError("personal exploration is incomplete")

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class CompletedPersonalExploration:
    claim: PersonalInterestClaim
    exploration: PersonalInterestExploration
    revision: int


class PersonalInterestStore(Protocol):
    def completed_unprojected(
        self, *, tenant_id: str, installation_id: str, now: datetime
    ) -> CompletedPersonalExploration | None: ...

    def claim_next(
        self, *, tenant_id: str, installation_id: str, now: datetime
    ) -> PersonalInterestClaim | None: ...

    def complete(
        self,
        claim: PersonalInterestClaim,
        exploration: PersonalInterestExploration,
        *,
        now: datetime,
    ) -> CompletedPersonalExploration: ...

    def mark_projected(
        self, completed: CompletedPersonalExploration, *, now: datetime
    ) -> None: ...

    def record_failure(
        self, claim: PersonalInterestClaim, error: Exception, *, now: datetime
    ) -> None: ...


class PersonalInterestModel(Protocol):
    def explore(self, claim: PersonalInterestClaim) -> PersonalInterestExploration: ...


class PersonalInterestMemory(Protocol):
    def retain_bounded(
        self, document: ConversationMemoryDocument, *, now: datetime
    ) -> object: ...


_StoreT = TypeVar("_StoreT")


class _PersonalWorkerBase(Generic[_StoreT]):
    def __init__(
        self, store: _StoreT, model: PersonalInterestModel, memory: PersonalInterestMemory
    ) -> None:
        self._store = store
        self._model = model
        self._memory = memory


class PersonalInterestWorker(_PersonalWorkerBase[PersonalInterestStore]):
    """Finish or project one durable interest without blocking conversation."""

    def __init__(self, store, model, memory, *, execute_native=None):
        super().__init__(store, model, memory)
        self._execute_native = execute_native

    def run_once(self, *, tenant_id: str, installation_id: str, now: datetime) -> str:
        if task_runtime.engine is not None and getattr(task_runtime.engine, "INITIATIVE_VERSION", None) == 1:
            return task_runtime.engine.initiative_once(self, tenant_id, installation_id, now)
        completed = self._store.completed_unprojected(
            tenant_id=tenant_id, installation_id=installation_id, now=now
        )
        if completed is not None:
            self._project(completed, now=now)
            return "projected"
        claim = self._store.claim_next(
            tenant_id=tenant_id, installation_id=installation_id, now=now
        )
        if claim is None:
            return "idle"
        if claim.execution_mode == "autonomous_task":
            try:
                if self._execute_native is None:
                    raise RuntimeError("native initiative executor unavailable")
                reply = self._execute_native(claim)
                from eva.application.initiative_execution import NativeInitiativeDelegation

                if isinstance(reply, NativeInitiativeDelegation):
                    return "pending"
                result = self._store.complete_native(claim, reply, now=now)
                return (
                    "completed"
                    if result is not None and result.phase == "initiative_completed"
                    else "blocked"
                )
            except Exception as error:
                self._store.block_native(claim, error, now=now)
                return "blocked"
        try:
            exploration = self._model.explore(claim)
        except Exception as error:
            self._store.record_failure(claim, error, now=now)
            return "failed"
        completed = self._store.complete(claim, exploration, now=now)
        try:
            self._project(completed, now=now)
        except Exception:
            # The completed result is durable. A later run retries only projection.
            return "projection_failed"
        return "completed"

    def _project(
        self, completed: CompletedPersonalExploration, *, now: datetime
    ) -> None:
        claim = completed.claim
        exploration = completed.exploration
        timestamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._memory.retain_bounded(
            ConversationMemoryDocument(
                tenant_id=claim.tenant_id,
                installation_id=claim.installation_id,
                principal_id=claim.principal_id,
                conversation_id=claim.conversation_id,
                document_id=f"{claim.intent_id}:exploration:v1",
                content=(
                    f"Eva's eigen ontwikkeldoel: {claim.title}\n"
                    f"Waarom dit bij haar past: {claim.motivation}\n"
                    f"Onderzoeksvraag: {claim.question}\n"
                    "Eva's eerste verkenning (modelinzicht, geen extern geverifieerd "
                    f"feit): {exploration.text}"
                ),
                occurred_at=timestamp,
                source_ref=claim.intent_id,
                evidence_ref=f"personal-exploration:{exploration.text_sha256}",
                privacy_class="internal",
                trust="model_inference_unconfirmed",
                audience=MemoryAudience.private_person(principal_id=claim.principal_id),
            ),
            now=now,
        )
        self._store.mark_projected(completed, now=now)


__all__ = [
    "CompletedPersonalExploration",
    "PersonalInterestClaim",
    "PersonalInterestExploration",
    "PersonalInterestMemory",
    "PersonalInterestModel",
    "PersonalInterestStore",
    "PersonalInterestWorker",
]
