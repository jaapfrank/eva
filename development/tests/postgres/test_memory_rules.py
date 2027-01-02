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
from eva.application.task_runtime import engine
from eva.application.memory_audience import MemoryAudience
from eva.contracts.base import JsonValue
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
    from eva.adapters.postgres.people_memory_overview import PeopleMemoryOverviewError
    from eva.application.memory_audience import TelegramGroupConsentReference, memory_audience_to_wire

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
    status = engine().people_memory_erased(wire, True)
    assert (status.document_id, status.principal_id, status.audience) == (proof[2], proof[3], proof[4])
    assert not hasattr(status, "content")
    with pytest.raises(PeopleMemoryOverviewError, match="proof differs"):
        engine().people_memory_erased(dict(wire, principal_id="other"), True)
    other = memory_audience_to_wire(MemoryAudience.private_person(principal_id="other"))
    with pytest.raises(PeopleMemoryOverviewError, match="scope is invalid"):
        engine().people_memory_erased(dict(wire, audience=other), True)
    with pytest.raises(PeopleMemoryOverviewError, match="not canonical"):
        engine().people_memory_erased(dict(wire, retention_until="2026-03-08T11:00:3Z"), True)
    legacy = dict(wire)
    del legacy["audience"]
    assert engine().people_memory_erased(legacy, True).audience == status.audience
    with pytest.raises(PeopleMemoryOverviewError, match="lacks its original audience"):
        engine().people_memory_erased(dict(legacy, conversation_id="telegram:-123"), True)
    chat = "-123"
    group = MemoryAudience.telegram_group(
        principal_id=DOC.principal_id, group_chat_id=chat,
        consent_ref=TelegramGroupConsentReference(DOC.principal_id, chat, "telegram-group-consent:example"),
    )
    group_source = dict(wire, conversation_id=f"telegram:{chat}", audience=memory_audience_to_wire(group))
    assert engine().people_memory_erased(group_source, True).audience == group
    assert _validate_erased_queued_data(group_source)[4] == group
    for invalid in (dict(wire, conversation_id=f"telegram:{chat}"),
                    dict(group_source, conversation_id="telegram:-456")):
        with pytest.raises(PeopleMemoryOverviewError, match="differs from chat"):
            engine().people_memory_erased(invalid, True)
        with pytest.raises(RuntimeError, match="differs from chat"):
            _validate_erased_queued_data(invalid)
    with pytest.raises(RuntimeError, match="proof differs"):
        _validate_erased_queued_data(dict(wire, principal_id="other"))
    with pytest.raises(RuntimeError, match="retention precedes"):
        _validate_erased_queued_data(dict(wire, retention_until="2025-03-08T11:00:00Z"))


def test_cohort_selection_streams_unsorted_sources_and_enforces_identity():
    runtime = engine()
    originals = [replace(DOC, retention_mode="dream", source_ref=f"{i:02}",
                         document_id=f"private:exchange:{i:02}") for i in range(40)]
    later = replace(originals[0], privacy_class="restricted", occurred_at="2026-03-08T12:00:00Z")
    cohort, manifest = runtime.retention_cohort(iter([later, *reversed(originals)]))
    assert cohort == "memory-dream:" + canonical_sha256(manifest)
    assert manifest["members"] == [
        {"document_id": doc.document_id,
         "source_payload_sha256": canonical_sha256(runtime.retention_data(doc))}
        for doc in originals[:32]
    ]
    assert runtime.retention_cohort(iter(())) is None
    with pytest.raises(ValueError, match="immediate record"):
        runtime.retention_cohort(iter([*originals, DOC]))


def test_audit_measures_utf8_without_retaining_a_conversation():
    from types import SimpleNamespace

    runtime = engine()
    audit = runtime.RetentionAudit("2026-03-09T12:00:00Z", "2026-03-10T00:00:00Z")
    doc = replace(DOC, content="café 🌍")
    data = PostgresMemoryOutbox._document_data(doc)
    queued = event(1, "MEMORY_RETAIN_QUEUED", "memory_queued", "active", 0, data)
    state = SimpleNamespace(phase="memory_queued", status="active", revision=1, checkpoint_id="1")
    assert audit.retain(state, (queued,), frozenset()) == (doc.document_id, doc.content)
    assert audit.retain(state, (replace(queued, payload_sha256="0" * 64),), frozenset()) is None
    assert not audit.exchanges()
    key = "typed_learning_or_immediate_retained"
    assert audit.finish(set()) == ({key: 1}, {key: len(doc.content.encode())})


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("status", ["completed", "failed"])
def test_streamed_operation_family_requires_every_child(reverse, status):
    payload = {
        "type": "retain", "bank_id": "bank", "operation_id": "selected",
        "contents": [{
            "document_id": "source", "content": "é" * 50,
            "context": "Eva conversation and experience memory", "tags": ["eva-memory"],
            "metadata": {"selection_policy": "later-useful-knowledge-v2",
                         "trust": "direct_user", "principal_id": "person"},
        }],
    }
    child = {"operation_id": "selected", "status": "completed", "operation_type": "retain",
             "bank_id": "bank", "task_payload": payload,
             "result_metadata": {"parent_operation_id": "root", "extraction_errors_count": 0,
                                 "unit_ids_count": 0}}
    parent = dict(child, operation_id="root", result_metadata={}, task_payload=None)
    sibling = dict(child, operation_id="other", status=status, task_payload=None)
    digest = sha256(("é" * 50).encode()).hexdigest()
    rows = [child, sibling, parent]
    total, counts, sizes, matches = engine().retention_operations(
        reversed(rows) if reverse else iter(rows), {"source": digest}, {}, True,
    )
    category = ("eligible_closed_family_direct_user_gt96b" if status == "completed"
                else "insufficiently_bound_or_error_preserved")
    assert total == 3 and counts == {category: 1} and sizes == {category: 100}
    assert matches == ({"source": [("bank", "root", digest)]} if status == "completed" else {})

def test_recall_plan_bounds_once_per_variant_and_shares_between_banks(monkeypatch):
    from types import SimpleNamespace
    from eva.adapters.projection import hindsight

    seen = []

    def bound(text):
        seen.append(text)
        return text[:6]

    monkeypatch.setattr(hindsight, "_bounded_recall_query", bound)
    query = SimpleNamespace(
        tenant_id="test", installation_id="install", principal_id="owner",
        audience=DOC.audience, project_id="project", subject_ids=("owner",),
        scope={"observation_binding_sha256": "e" * 64},
        query_text="shared first", query_purpose="private",
    )
    adapter = SimpleNamespace(
        _private_recall_principals=lambda _: ("owner",),
        _require_private_recall_audience=lambda _: None, _private_shield=None,
        _person_tag=lambda person: person, ensure_bank=lambda tenant, bank: bank,
        _project_partition=lambda installation, project: project,
        _observation_partition=lambda installation, binding: "observation",
        _recall_query_variants=lambda text, query_purpose: (text, "shared second", "anchor"),
    )
    _, _, _, _, requests = engine().retention_plan(adapter, query)
    assert seen == ["shared first", "shared second", "anchor"]
    assert [(text, bank) for text, bank, _, _ in requests] == [
        (text, bank) for text in ("shared", "anchor")
        for bank in ("install", "project", "observation")
    ]
    assert requests[0][2:] == (None, None)
    assert requests[1][2:] == ("project", None)
    assert requests[2][2:] == ("project", "e" * 64)
    adapter._private_shield = lambda: True
    assert engine().retention_plan(adapter, query) is None
    assert len(seen) == 3


def test_learning_edges_deduplicate_and_fail_closed_on_damaged_link():
    from types import SimpleNamespace

    def edge(evidence: str | None):
        value: dict[str, JsonValue] = {"principal_id": "owner", "source_ref": "current",
                 "evidence_ref": evidence, "previous_source_ref": "old",
                 "previous_evidence_ref": "before"}
        payload: dict[str, JsonValue] = {"data": value}
        return SimpleNamespace(event_type="HUMAN_UNDERSTANDING_ADMITTED",
                               payload=payload, payload_sha256=bytes.fromhex(canonical_sha256(payload)))

    evidence = "human-understanding:" + "f" * 64
    key = ("owner", "old", "before")
    assert engine().retention_successors(iter([edge(evidence), edge(evidence)])) == {
        key: (("current", evidence),)
    }
    assert engine().retention_successors(iter([edge(evidence), edge(None)])) == {key: None}


def test_overview_cache_bounds_first_scan_and_replaces_changed_proofs(monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace
    from eva.adapters.postgres.people_memory_overview import PostgresPeopleMemoryOverview

    rows = [(SimpleNamespace(thread_id=str(n), revision=1), ()) for n in range(8200)]
    timeline = SimpleNamespace(
        list_checkpoints=lambda **kwargs: (),
        iter_threads=lambda **kwargs: iter(rows),
    )
    overview = object.__new__(PostgresPeopleMemoryOverview)
    monkeypatch.setattr(overview, "_timeline", timeline, raising=False)
    monkeypatch.setattr(
        overview, "_validate_memory_timeline",
        lambda state, events: "needs_help" if state.revision == 2 else "up_to_date",
    )
    assert overview._memory_flow_status() == ("up_to_date", None)
    cache = vars(overview)["_validated_retain_cache"]
    assert len(cache) == 8192
    rows[0] = (SimpleNamespace(thread_id="0", revision=2), ())
    assert overview._memory_flow_status() == ("needs_help", None)
    assert len(cache) == 8192 and cache["0"][1] == "needs_help"
