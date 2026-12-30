"""Typed provisional learning records carried by existing conversation memory."""
from __future__ import annotations

import hashlib as hashlib
from typing import Any

from eva.application.memory import ConversationMemoryDocument
from eva.application.task_runtime import engine
# Native person projection uses both hashlib and the canonical encoder here.
from eva.contracts.canonical_json import canonical_json_bytes as canonical_json_bytes, canonical_sha256

CONTENT_PREFIX = "Eva human understanding v1\n"
EVIDENCE_PREFIX = "human-understanding:"
MAX_LEARNING_RECORDS = 8


def validate_feedback_application(value, *, source=None):
    return engine().learning_feedback(value, source)


def is_human_understanding_reference(value: object) -> bool:
    return engine().learning_reference(value)


def _timestamp(value: object) -> str:
    return engine().learning_timestamp(value)


def _record(payload: object) -> dict[str, Any]:
    return engine().learning_record(payload)


def parse_human_understanding_record(content: str, *, evidence_ref: str) -> dict[str, Any]:
    """Parse exact canonical source bytes; extraction text is never a record."""
    return engine().learning_parse(content, evidence_ref, CONTENT_PREFIX)


def human_understanding_document_id(*, tenant_id: str, installation_id: str,
                                    principal_id: str, conversation_id: str,
                                    source_ref: str, evidence_ref: str) -> str:
    return EVIDENCE_PREFIX + canonical_sha256([
        tenant_id, installation_id, principal_id, conversation_id, source_ref, evidence_ref,
    ])


def build_human_understanding_document(turn, arguments: dict[str, Any], *,
                                      retention_until: str | None = None,
                                      replay_version: int | None = None) -> ConversationMemoryDocument:
    """Bind model meaning to the current real private ingress and host-owned scope."""
    return prepare_human_understanding_document(
        turn, arguments, retention_until=retention_until, replay_version=replay_version,
    )[0]


def prepare_human_understanding_document(
    turn, arguments: dict[str, Any], *, retention_until: str | None = None,
    replay_version: int | None = None,
) -> tuple[ConversationMemoryDocument, dict[str, Any]]:
    """Return the validated record with the document so admission need not parse its own output."""
    version = 2 if replay_version is None else replay_version
    record, content, evidence_ref = engine().learning_document(turn, arguments, version, CONTENT_PREFIX)
    document = ConversationMemoryDocument(
        tenant_id=turn.tenant_id, installation_id=turn.installation_id,
        principal_id=turn.principal_id, conversation_id=turn.conversation_id,
        document_id=human_understanding_document_id(
            tenant_id=turn.tenant_id, installation_id=turn.installation_id,
            principal_id=turn.principal_id, conversation_id=turn.conversation_id,
            source_ref=turn.message_id, evidence_ref=evidence_ref),
        content=content,
        occurred_at=turn.occurred_at, source_ref=turn.message_id, evidence_ref=evidence_ref,
        privacy_class="confidential", trust="model_inference_unconfirmed",
        audience=turn.audience, project_id=turn.project_id, retention_until=retention_until,
    )
    return document, record


def validate_human_understanding_context(context: object, *, source_ref: str,
                                         evidence_ref: str) -> dict[str, Any]:
    """Validate a host-resolved chain before it enters model context."""
    return engine().learning_context(context, source_ref, evidence_ref, MAX_LEARNING_RECORDS)


def _learning_entry(fact, head, now):
    return engine().learning_entry(fact, head, now)


def person_projection(memory, *, maximum_bytes: int = 8192) -> tuple[dict[str, Any], set[str]]:
    """Project current heads and their fallback exclusions from one validated snapshot."""
    return engine().person_projection(memory, maximum_bytes)


def current_person_context(memory, *, maximum_bytes: int = 8192) -> dict[str, Any]:
    return person_projection(memory, maximum_bytes=maximum_bytes)[0]


def person_context_fact_ids(memory, context: dict[str, Any]) -> set[str]:
    """Support callers with a previously projected context, including custom limits."""
    return engine().person_context_fact_ids(memory, context)


def current_learning_chain(reference, source):
    """Match the selected source to a current revision before projecting its head."""
    return engine().current_learning_chain(reference, source, MAX_LEARNING_RECORDS)


def owner_card_evidence(memory, installation_id: str) -> dict[str, Any]:
    """Keep provenance on disk. Private content requires fresh authority on each turn."""
    return engine().owner_card_evidence(memory, installation_id)
