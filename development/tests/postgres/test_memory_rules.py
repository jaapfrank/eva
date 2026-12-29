"""Durable memory proof tests without a live provider or database."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest

from eva.adapters.postgres.memory_outbox import (
    PostgresMemoryOutbox,
    conversation_memory_document_from_outbox_data,
    validate_historical_retain_prefix,
)
from eva.adapters.postgres.operational_timeline import TimelineEvent
from eva.application.memory import ConversationMemoryDocument
from eva.application.memory_audience import MemoryAudience
from eva.contracts.canonical_json import canonical_sha256


DOC = ConversationMemoryDocument(
    tenant_id="test", installation_id="installation", principal_id="owner",
    conversation_id="private", document_id="private:exchange:test", content="synthetic",
    source_ref="test", evidence_ref="test:ref", occurred_at="2026-03-08T11:00:00Z",
    privacy_class="internal", trust="direct_user",
    audience=MemoryAudience.private_person(principal_id="owner"),
)
THREAD = PostgresMemoryOutbox._thread_id(DOC.document_id)
NOW = datetime(2026, 3, 8, 11, tzinfo=UTC)
HASH = sha256(DOC.content.encode()).hexdigest()


def event(sequence, kind, phase, status, retry, data, error=None):
    operation = str(uuid5(NAMESPACE_URL, DOC.document_id))
    time = NOW + timedelta(seconds=sequence)
    payload = {"checkpoint": {
        "checkpoint_id": str(sequence), "operation_id": operation,
        "phase": phase, "status": status, "revision": sequence,
        "deadline": None, "retry_count": retry, "last_error_fingerprint": error,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }, "data": data}
    return TimelineEvent(UUID(int=sequence), THREAD, sequence, str(sequence), operation, kind,
                         payload, canonical_sha256(payload), time)


def validate(*events):
    timeline: Any = None  # No dream reconciliation in these isolated timelines.
    return validate_historical_retain_prefix(
        timeline, tenant_id=DOC.tenant_id, installation_id=DOC.installation_id,
        thread_id=THREAD, prefix=events,
    )


def test_durable_document_legacy_and_group_audiences():
    wire = PostgresMemoryOutbox._document_data(DOC)
    assert conversation_memory_document_from_outbox_data(wire) == DOC
    del wire["audience"]
    assert conversation_memory_document_from_outbox_data(wire) == DOC
    with pytest.raises(RuntimeError, match="legacy Telegram group"):
        conversation_memory_document_from_outbox_data(dict(wire, conversation_id="telegram:-55"))
    with pytest.raises(RuntimeError, match="fields are malformed"):
        conversation_memory_document_from_outbox_data(dict(wire, author="other"))


def test_retain_retry_and_success_share_proof_without_replay():
    first = event(1, "MEMORY_RETAIN_QUEUED", "memory_queued", "active", 0,
                  PostgresMemoryOutbox._document_data(DOC))
    attempt = event(2, "MEMORY_RETAIN_ATTEMPTED", "memory_retaining", "waiting_for_proof", 1,
                    dict(document_id=DOC.document_id, attempt=1))
    retry = event(3, "MEMORY_RETAIN_RETRY_SCHEDULED", "memory_retry", "failed", 1,
                  dict(document_id=DOC.document_id, error_fingerprint=HASH, retry_count=1), HASH)
    again = event(4, "MEMORY_RETAIN_ATTEMPTED", "memory_retaining", "waiting_for_proof", 2,
                  dict(document_id=DOC.document_id, attempt=2), HASH)
    success = event(5, "MEMORY_RETAIN_SUCCEEDED", "memory_retained", "completed", 2,
                    dict(document_id=DOC.document_id, bank_id="bank", content_sha256=HASH))
    result = validate(first, attempt, retry, again, success)
    assert (result.defect_code, result.terminal_disposition, result.prefix_retry_count) == (None, "retained", 2)
    with pytest.raises(RuntimeError, match="operation binding differs"):
        validate(first, replace(attempt, operation_id="other"))
    with pytest.raises(RuntimeError, match="checkpoint differs"):
        validate(first, replace(attempt, checkpoint_id="other"))
    with pytest.raises(RuntimeError, match="attempt event is malformed"):
        validate(first, event(2, "MEMORY_RETAIN_ATTEMPTED", "memory_retaining", "waiting_for_proof", 1,
                              dict(document_id=DOC.document_id, attempt=True)))


def test_out_of_order_zero_selection_is_not_a_bad_hash():
    first = event(1, "MEMORY_RETAIN_QUEUED", "memory_queued", "active", 0,
                  PostgresMemoryOutbox._document_data(DOC))
    receipt = dict(document_id=DOC.document_id, bank_id="bank", content_sha256=HASH,
                   selected_fact_count=0, operation_id="operation")
    zero = event(2, "MEMORY_RETAIN_NOT_SELECTED", "memory_not_selected", "completed", 0, receipt)
    result = validate(first, zero)
    assert (result.defect_code, result.terminal_disposition) == ("success_out_of_order", "not_selected")
    receipt["content_sha256"] = "0" * 64
    with pytest.raises(RuntimeError, match="zero-selection receipt differs"):
        validate(first, zero)


def test_erasure_remains_bound_to_source_and_author():
    from eva.adapters.postgres.memory_outbox import _validate_erased_queued_data

    wire = PostgresMemoryOutbox._document_data(DOC)
    del wire["content"]
    wire["content_erasure"] = {
        "contract": "EvaConversationContentErasure/v1",
        "erased_at": "2026-03-08T11:00:02Z",
        "message_sha256": sha256(DOC.source_ref.encode()).hexdigest(),
        "principal_sha256": sha256(DOC.principal_id.encode()).hexdigest(),
        "operation_sha256": HASH, "status": "erased",
    }
    proof = _validate_erased_queued_data(wire)
    assert proof[6:8] == (None, None)
    with pytest.raises(RuntimeError, match="proof differs"):
        _validate_erased_queued_data(dict(wire, principal_id="other"))
    with pytest.raises(RuntimeError, match="retention precedes"):
        _validate_erased_queued_data(dict(wire, retention_until="2025-03-08T11:00:00Z"))
