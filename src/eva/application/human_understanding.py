"""Typed provisional learning records carried by existing conversation memory."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from eva.application.memory import ConversationMemoryDocument
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256

CONTENT_PREFIX = "Eva human understanding v1\n"
EVIDENCE_PREFIX = "human-understanding:"
MAX_LEARNING_RECORDS = 8
_ARGUMENT_FIELDS = frozenset({
    "kind", "interpretation", "uncertainty_reason", "review_at", "outcome",
    "previous_source_ref", "previous_evidence_ref",
})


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
    if (not isinstance(content, str) or not content.startswith(CONTENT_PREFIX)
            or len(content.encode("utf-8")) > 16384
            or not is_human_understanding_reference(evidence_ref)):
        raise ValueError("learning source envelope differs")
    try:
        payload = _record(json.loads(content[len(CONTENT_PREFIX):]))
    except (TypeError, json.JSONDecodeError):
        raise ValueError("learning source JSON differs") from None
    encoded = canonical_json_bytes(payload)
    if (content != CONTENT_PREFIX + encoded.decode("utf-8")
            or evidence_ref != EVIDENCE_PREFIX + hashlib.sha256(encoded).hexdigest()):
        raise ValueError("learning source bytes or evidence hash differ")
    return payload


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
    if (turn.audience.kind != "private_person"
            or turn.audience.principal_id != turn.principal_id
            or turn.observation_binding is not None
            or not isinstance(arguments, dict) or arguments.keys() != _ARGUMENT_FIELDS):
        raise ValueError("learning arguments or private source scope differ")
    from eva.application.preference_feedback import local_preference
    version = 2 if replay_version is None else replay_version
    if version == 2 and local_preference(turn.text, arguments["kind"]):
        raise ValueError("one-off adjustment is outside lasting person context")
    payload = _record({
        **arguments, "version": version, "recorded_at": _timestamp(turn.occurred_at),
        "source_text_sha256": hashlib.sha256(turn.text.encode("utf-8")).hexdigest(),
    })
    encoded = canonical_json_bytes(payload)
    evidence_ref = EVIDENCE_PREFIX + hashlib.sha256(encoded).hexdigest()
    return ConversationMemoryDocument(
        tenant_id=turn.tenant_id, installation_id=turn.installation_id,
        principal_id=turn.principal_id, conversation_id=turn.conversation_id,
        document_id=human_understanding_document_id(
            tenant_id=turn.tenant_id, installation_id=turn.installation_id,
            principal_id=turn.principal_id, conversation_id=turn.conversation_id,
            source_ref=turn.message_id, evidence_ref=evidence_ref),
        content=CONTENT_PREFIX + encoded.decode("utf-8"),
        occurred_at=turn.occurred_at, source_ref=turn.message_id, evidence_ref=evidence_ref,
        privacy_class="confidential", trust="model_inference_unconfirmed",
        audience=turn.audience, project_id=turn.project_id, retention_until=retention_until,
    )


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
