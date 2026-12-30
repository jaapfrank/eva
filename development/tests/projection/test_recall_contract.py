"""One wire contract for deferred, single-request and parallel recall."""

from dataclasses import replace
from threading import get_ident
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.application.conversation import DEFERRED_MEMORY_PROJECTION
from eva.application.conversation_preparation import TurnPorts
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256
from eva.contracts.memory import RecalledFact
from tests.projection.test_hindsight import _query


def test_single_and_parallel_recall_preserve_ranked_evidence(monkeypatch):
    engine = HindsightMemoryEngine(
        HindsightProjectionConfig("http://memory.local"),
        private_source_resolver=lambda *_: (),
    )
    monkeypatch.setattr(engine, "ensure_bank", lambda *_: "bank")
    calls = []

    def request(method, path, body):
        assert method == "POST" and path.endswith("/memories/recall")
        calls.append((body["query"], get_ident()))
        return 200, {"results": [
            {"id": key, "text": "Test", "scores": {"final": score},
             "metadata": {"source_ref": f"event:{key}", "trust": trust}}
            for key, score, trust in [("a", 0.6, "verified_external"), ("z", 0.9, "direct_user")]
        ]}

    monkeypatch.setattr(engine, "_request", request)
    query = replace(_query(), query_text="Test")
    single = engine.recall_for_presence(query)
    assert calls == [("Test", get_ident())]
    calls.clear()
    parallel = engine.recall_for_presence(replace(query, query_text="Test boomgaard"))
    assert sorted(text for text, _ in calls) == ["Test boomgaard", "boomgaard"]
    assert parallel == single
    assert [fact.source_ref for fact in single.confirmed_facts] == ["event:z", "event:a"]
    # Recreate the former intermediate models only in this equivalence test.
    rows = [
        RecalledFact(rank=rank, fact_id=f"hindsight:{key}", source_event_ids=[f"event:{key}"],
                     trust="confirmed_direct_user" if key == "z" else "verified_external",
                     ranking_reason="hindsight_temporal_semantic_match")
        for rank, key in [(1, "z"), (2, "a")]
    ]
    baseline = {
        "schema_version": 1, "contract": "MemoryRecall/v1", "recall_id": query.recall_id,
        "query_purpose": query.query_purpose, "tenant_id": query.tenant_id,
        "principal_id": query.principal_id, "conversation_id": query.conversation_id,
        "project_id": query.project_id, "requested_valid_at": query.requested_valid_at,
        "admitted_fact_ids_sha256": canonical_sha256(["hindsight:a", "hindsight:z"]),
        "selected": [row.model_dump(mode="json") for row in rows], "excluded_reasons": {},
        "projection_version": "hindsight-0.9.1-v1", "scope_sha256": canonical_sha256(query.scope),
        "created_at": query.requested_valid_at,
    }
    assert canonical_json_bytes(single.recall) == canonical_json_bytes(baseline)
    invalid = rows[0].model_dump(mode="json")
    invalid["source_event_ids"] = []
    with pytest.raises(ValidationError, match="source_event_ids"):
        query.build_recall(projection_version="test", selected=[invalid])


def test_deferred_memory_preserves_distinct_creation_time_and_scope():
    query = _query()
    turn = SimpleNamespace(message_id="turn", occurred_at="2026-08-23T10:00:01Z")
    deferred = TurnPorts(None, turn, (), None, None).blank_memory(query, "Brief")
    empty = HindsightMemoryEngine._empty_presence(query)
    assert deferred.style_mirror == "Brief" and empty.style_mirror is None
    assert deferred.confirmed_facts == empty.confirmed_facts == ()
    assert deferred.recall.admitted_fact_ids_sha256 == canonical_sha256([])
    assert deferred.recall == empty.recall.model_copy(update={
        "projection_version": DEFERRED_MEMORY_PROJECTION, "created_at": turn.occurred_at,
    })
