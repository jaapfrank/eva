"""Host-owned reusable artifact references, separate from personal facts.

A search hit is only a candidate ID. No procedure text acquires execution or
memory-fact authority through this boundary.
"""
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import json
from typing import Protocol

from eva.application.memory import ConversationMemoryDocument
from eva.application.memory_audience import MemoryAudience
from eva.application.task_runtime import engine as task_engine


class ProcedureReferenceRejected(ValueError):
    pass


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ProcedureReferenceRejected("unbound time")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class ProcedureScope:
    tenant_id: str
    installation_id: str
    principal_id: str
    project_id: str | None = None


@dataclass(frozen=True, slots=True)
class ProcedureReference:
    document_id: str
    use_when: str
    path: str
    content_sha256: str
    source_call_id: str
    source_message_id: str
    tool_configuration_sha256: str
    receipt_sha256: str
    retention_until: str


MAX_RESOLVED_CONTENT_BYTES = 16384


@dataclass(frozen=True, slots=True)
class ResolvedProcedure:
    reference: ProcedureReference
    untrusted_content: str
    skill_package: object | None = None
    skill_package_content: bytes | None = None


@dataclass(frozen=True, slots=True)
class VerifiedSaveSource:
    """Loaded by the host receipt port, never accepted from model tool arguments."""
    scope: ProcedureScope
    admission: dict
    terminal_event_type: str
    proof: dict


class ProcedureSources(Protocol):
    def record_source(self, document: ConversationMemoryDocument): ...
    def resolve_source(self, document_id: str, *, principal_id: str,
                       project_id: str | None) -> ConversationMemoryDocument | None: ...


class ProcedureHost(Protocol):
    def load_save(self, scope: ProcedureScope, call_id: str) -> VerifiedSaveSource: ...
    def permits(self, scope: ProcedureScope, path: str) -> bool: ...
    def read_current(self, scope: ProcedureScope, path: str) -> bytes: ...
    def source_active(self, scope: ProcedureScope, source_message_id: str) -> bool: ...


def verified_save_arguments(admission: dict) -> dict:
    """Read a save's arguments without changing its durable receipt identity."""
    return task_engine().procedure_save_arguments(admission)


def verified_saved_artifact(scope: ProcedureScope, source_call_id: str, source: VerifiedSaveSource):
    """Validate one existing saved-document proof without designating a procedure."""
    return task_engine().procedure_saved_artifact(scope, source_call_id, source)


class ProcedureReferences:
    def __init__(self, sources: ProcedureSources, host: ProcedureHost):
        self._sources, self._host = sources, host

    def designate(self, scope: ProcedureScope, *, source_call_id: str,
                  use_when: str, now: str, retention_until: str) -> ProcedureReference:
        """Explicit reusable designation of an already verified save, not every save."""
        reference, conversation = task_engine().procedure_designate(
            self._host, scope, source_call_id, use_when, now, retention_until)
        document = ConversationMemoryDocument(
            tenant_id=scope.tenant_id, installation_id=scope.installation_id,
            principal_id=scope.principal_id, project_id=scope.project_id,
            conversation_id=conversation, document_id=reference.document_id,
            content=json.dumps({"contract": "ProcedureReference/v1", **asdict(reference)}, sort_keys=True),
            occurred_at=now, source_ref=reference.source_message_id, evidence_ref="verified-save:" + reference.receipt_sha256,
            privacy_class="confidential", trust="model_inference_unconfirmed",
            audience=MemoryAudience.private_person(principal_id=scope.principal_id),
            retention_until=retention_until)
        self._sources.record_source(document)
        return reference

    def resolve_candidates(self, scope: ProcedureScope, candidate_ids: tuple[str, ...],
                           *, now: str) -> tuple[ResolvedProcedure, ...]:
        if not candidate_ids:
            return ()
        return task_engine().procedure_resolve(
            self, scope, candidate_ids, now, MemoryAudience.private_person(principal_id=scope.principal_id))

    @staticmethod
    def _decode(content: str) -> ProcedureReference:
        try:
            wire = json.loads(content)
            if not isinstance(wire, dict) or wire.pop("contract") != "ProcedureReference/v1":
                raise ValueError("contract")
            return ProcedureReference(**wire)
        except (ValueError, TypeError, KeyError) as error:
            raise ProcedureReferenceRejected("invalid source reference") from error

    @staticmethod
    def _project(reference: ProcedureReference, current: bytes):
        if not reference.path.endswith(".skill.json"):
            return current, None, None
        from eva.application.skill_packages import AgentSkillPackage, MAX_PACKAGE_BYTES

        if len(current) > MAX_PACKAGE_BYTES * 2:
            raise ProcedureReferenceRejected("skill package envelope exceeds bound")
        try:
            package = AgentSkillPackage.from_wire(json.loads(current))
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
            raise ProcedureReferenceRejected("invalid current skill package") from error
        return package.resource("SKILL.md"), package, current


def procedure_action_thread_id(identity):
    """One host action identity for execution and later evidence lookup."""
    return task_engine().procedure_thread_id(identity)
