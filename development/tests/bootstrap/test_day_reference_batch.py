"""One current snapshot and one ordered reply read, no live database."""
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from tests.bootstrap.test_private_continuity_reads import _document, _event, _journal

from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources
from eva.application.memory import ConversationMemoryDocument
from eva.bootstrap import family_life
from eva.bootstrap import private_continuity as continuity

NOW = datetime(2026, 8, 25, 10, tzinfo=UTC)


def _case(monkeypatch):
    docs = tuple(_document(name, i) for i, name in enumerate(("b", "c", "a")))
    for doc in docs:
        doc.document_id = doc.conversation_id + ":exchange:" + doc.source_ref
        doc.evidence_ref = "conversation-reply:" + doc.source_ref
        doc.retention_mode = "dream"
        doc.trust = "direct_user"
    docs = tuple(ConversationMemoryDocument(**vars(doc), privacy_class="internal") for doc in docs)
    pairs = tuple((doc, "day_context") for doc in docs)
    journal = _journal()
    reader = PostgresOwnerMemorySources(journal._engine, tenant_id="tenant", installation_id="installation",
        owner=UUID(int=1), binding=UUID(int=2), authority_scope=journal._scope_value)
    read = Mock(return_value=tuple(reversed(pairs)))
    monkeypatch.setattr(reader, "_read", read)
    groups = Mock(return_value={"conversation:" + doc.source_ref: [_event(doc)] for doc in docs})
    monkeypatch.setattr(journal._timeline, "interest_events", groups)
    monkeypatch.setattr(journal._timeline, "events", Mock(side_effect=AssertionError("unexpected individual read")))
    runtime = SimpleNamespace(_owner_memory_sources=lambda: reader, _journal=lambda _: journal)
    return runtime, read, groups, pairs, continuity.engine().continuity_day(pairs, NOW, 3)


def test_three_day_pairs_use_one_source_and_one_journal_batch(monkeypatch):
    runtime, read, groups, pairs, view = _case(monkeypatch)
    result = list(family_life._pairs(runtime, view["sources"], NOW))
    assert [row["reply_text"] for row in result] == ["Reactie b", "Reactie c", "Reactie a"]
    read.assert_called_once_with(now=NOW, limit=3, _recent_private_exchanges=True,
        _day_references=tuple((d.principal_id, d.source_ref, d.evidence_ref) for d, _ in pairs))
    groups.assert_called_once()
    assert continuity.private_initiative_day_context_current(runtime, view, now=NOW)
    assert read.call_count == 2  # A fresh snapshot immediately before adoption.


@pytest.mark.parametrize("change", ["excerpt", "hash", "missing", "audience", "duplicate"])
def test_failed_selection_never_retries_with_a_different_snapshot(monkeypatch, change):
    runtime, read, groups, pairs, view = _case(monkeypatch)
    item = view["sources"][0]
    if change == "excerpt":
        item["text"] = "different"
    elif change == "hash":
        item["content_sha256"] = "00"*32
    elif change == "missing":
        read.return_value = pairs[1:]
    elif change == "audience":
        item["principal_id"] = "other"
    else:
        view["sources"][1] = dict(item, document_id="other")
    assert not continuity.private_initiative_day_context_current(runtime, view, now=NOW)
    read.assert_called_once()
    with pytest.raises(ValueError, match="source changed"):
        list(family_life._pairs(runtime, view["sources"], NOW))
    groups.assert_not_called()


def test_day_duplicates_require_identical_source_content_and_state(monkeypatch):
    runtime, _, _, pairs, _ = _case(monkeypatch)
    doc, state = pairs[0]
    other = replace(pairs[1][0], content=doc.content)
    reader = runtime._owner_memory_sources()
    monkeypatch.setattr(reader, "recent_private_exchanges",
                        lambda **kw: ((doc, state), (deepcopy(doc), state), (other, state)))
    view = continuity.private_initiative_day_context(runtime, now=NOW)
    assert [source["source_ref"] for source in view["sources"]] == [doc.source_ref, other.source_ref]
    changed = replace(doc, content=doc.content + " correction")
    cases = ((doc, state), (changed, state), (doc, "retained"))
    assert continuity._distinct_exchanges(cases) == cases
