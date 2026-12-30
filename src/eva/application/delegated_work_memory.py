"""Project a real task outcome into the existing person-scoped memory contract."""
from __future__ import annotations

from eva.application.memory import ConversationMemoryDocument
from eva.application.task_runtime import engine


def outcome_document(work, source, *, ingress_sha256: str) -> ConversationMemoryDocument:
    """Keep reported output distinct from confirmed lifecycle state and user facts."""
    return engine().delegation_outcome(work, source, ingress_sha256)


def document_binding_sha256(document: ConversationMemoryDocument) -> str:
    """Exact provenance, independent of the storage budget's retention deadline."""
    return engine().delegation_document_binding(document)
