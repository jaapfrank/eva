"""One private memory page and one canonical representation at each admission."""
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest

from eva.application.conversation import ConversationActionCall, ConversationTurn
from eva.application.human_understanding import (
    CONTENT_PREFIX, EVIDENCE_PREFIX, parse_human_understanding_record, prepare_human_understanding_document,
)
from eva.bootstrap.dashboard_memory import memory_view
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_json_bytes
from eva.providers.human_understanding_actions import ACTION, HumanUnderstandingActions

NOW = datetime(2026, 12, 1, tzinfo=UTC)
STAMP = "2026-12-01T00:00:00Z"


@pytest.mark.parametrize("version", (1, 2))
def test_round_trip_and_admission_use_the_same_canonical_bytes(version, monkeypatch):
    turn = ConversationTurn.private("tenant:t", "installation:i", "person:one", "dashboard:d",
                                    "message:m", "Ik werk graag in de tuin.", STAMP)
    arguments: dict[str, JsonValue] = {
        "kind": "person_hypothesis", "interpretation": "Houdt van tuinieren.",
        "uncertainty_reason": "Afgeleid uit één bericht.", "review_at": None,
        "outcome": "open", "previous_source_ref": None, "previous_evidence_ref": None,
    }
    doc, prepared = prepare_human_understanding_document(turn, arguments, replay_version=version)
    expected: dict[str, JsonValue] = {
        **arguments, "version": version, "recorded_at": STAMP,
        "source_text_sha256": sha256(turn.text.encode()).hexdigest(),
    }
    encoded = canonical_json_bytes(expected)
    assert prepared == expected
    assert doc.content == CONTENT_PREFIX + encoded.decode()
    assert doc.evidence_ref == EVIDENCE_PREFIX + sha256(encoded).hexdigest()
    assert parse_human_understanding_record(doc.content, evidence_ref=doc.evidence_ref) == expected
    with pytest.raises(ValueError):
        parse_human_understanding_record(doc.content + " ", evidence_ref=doc.evidence_ref)
    monkeypatch.setattr("eva.providers.human_understanding_actions.parse_human_understanding_record",
                        lambda *a, **k: pytest.fail("admission reparsed its own document"))
    actions = HumanUnderstandingActions(None, source_reader=None, submit=None)
    call = ConversationActionCall("fixture", ACTION, arguments)
    assert actions._validate(turn, call, None, None, NOW, replay_version=version) == doc


@pytest.mark.parametrize("missing", [None, "original", "revision"])
def test_dashboard_requires_both_references_in_one_authorized_page(missing):
    reads, checks = [], []
    principal = "person:one"
    doc = SimpleNamespace(occurred_at=STAMP, trust="model_inference_unconfirmed")

    def references(refs, *, now):
        reads.append(refs)
        assert now == NOW
        return tuple(None if key == missing else (key, doc, "retained") for _, key, _ in refs)

    reader = SimpleNamespace(_owner=principal, _tenant="tenant:t", _installation="installation:i",
        _binding="binding", document_references=references, owner_identity=lambda **k: {"scope": "own_private_memory"},
        page=lambda **k: checks.append(k))
    fact = SimpleNamespace(subject=principal, source_ref="original", evidence_ref="initial", fact_id="f",
        predicate="memory.observation", value={"text": "old text", "mentioned_names": ["Mila", "Mila"],
            "learning_context": {"records": [{"source_ref": "revision", "evidence_ref": "new",
                                               "record": {"interpretation": "Revised."}}]}})
    memory = SimpleNamespace(recall_for_presence=lambda query: SimpleNamespace(confirmed_facts=(fact,)))
    runtime = SimpleNamespace(_owner_memory_sources=lambda: reader, _memory=memory)
    result = memory_view(runtime, "Mila", now=NOW)
    assert checks == [{"now": NOW, "limit": 1}] * 2
    assert reads == [((principal, "original", "initial"), (principal, "revision", "new"))]
    if missing:
        assert not result["memories"] and not result["mentioned_names"]
    else:
        assert result["mentioned_names"] == ["Mila"]
        assert result["memories"] == [{"id": "f", "text": "Revised.", "source_id": "revision",
            "source_at": STAMP, "kind": "inference", "trust": doc.trust, "retention_state": "retained"}]
