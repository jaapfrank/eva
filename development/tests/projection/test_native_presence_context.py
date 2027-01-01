"""Private projection keeps the exact request identity and current source scope."""

from dataclasses import replace

import pytest

from eva.adapters.projection.hindsight import (
    HindsightMemoryEngine,
    HindsightMemoryScopeError,
    HindsightProjectionConfig,
)
from tests.projection.test_hindsight import _query


@pytest.mark.parametrize("field", ["conversation_id", "recall_id"])
def test_same_second_and_text_cannot_replay_another_request(monkeypatch, field):
    lookups = []
    sources = []
    memory = HindsightMemoryEngine(
        HindsightProjectionConfig("http://memory.local"),
        private_source_resolver=lambda query, refs: sources.append((query, refs)) or (),
    )
    monkeypatch.setattr(memory, "ensure_bank", lambda *_: "bank")

    def read(method, path, body):
        assert method == "POST" and path.endswith("/recall")
        lookups.append(body["query"])
        return 200, {"results": []}

    monkeypatch.setattr(memory, "_request", read)
    first = replace(_query(), query_text="Test")
    second = replace(first, **{field: "different"})
    for query in (first, second, first):
        result = memory.recall_for_presence_fast(query)
        assert result.recall.recall_id == query.recall_id
        assert result.recall.conversation_id == query.conversation_id
        assert result.confirmed_facts == ()
    assert lookups == ["Test", "Test"]
    assert sources == [(first, ()), (second, ()), (first, ())]


@pytest.mark.parametrize("path", ["read_style_context", "read_contact_context"])
def test_missing_subject_precedes_alias_and_journal_resolution(path):
    def forbidden(*_):
        pytest.fail("unscoped read reached the source")

    memory = HindsightMemoryEngine(
        HindsightProjectionConfig("http://memory.local"),
        private_source_resolver=forbidden, private_alias_resolver=forbidden,
    )
    with pytest.raises(HindsightMemoryScopeError, match="admitted principal"):
        getattr(memory, path)(replace(_query(), subject_ids=("other",)))


@pytest.mark.parametrize("extra", [None, "development", "shield"])
def test_contact_reuses_only_the_current_post_source_check(monkeypatch, extra):
    from eva.application import housemate_development

    query = _query()
    calls = []

    def aliases(_):
        calls.append("binding")
        return ("alias",)

    def sources(*_):
        calls.append("source")
        return ()

    def project(current, *_):
        calls.append("development")
        return current

    def shield():
        calls.append("shield")
        return False

    monkeypatch.setattr(housemate_development, "with_current_development", project)
    memory = HindsightMemoryEngine(
        HindsightProjectionConfig("http://memory.local"),
        private_alias_resolver=aliases,
        private_source_resolver=sources,
        development_projection=object() if extra == "development" else None,
        private_shield=shield if extra == "shield" else None,
    )
    for _ in range(2):
        calls.clear()
        memory.read_contact_context(query)
        assert calls.count("source") == 1
        assert calls.count("binding") == (2 if extra is None else 3)
        assert calls[0] == calls[-1] == "binding"
        assert calls.index("source") < calls.index("binding", 1)


def test_revocation_during_source_read_discards_contact():
    from eva.application.preference_feedback import PrivateSources, preference_hint
    from tests.application.test_preference_feedback import history, query

    request = query()
    rows = history()
    assert preference_hint(request, rows, (request.principal_id,))
    linked = True

    def sources(*_):
        nonlocal linked
        linked = False
        return PrivateSources((), rows)

    memory = HindsightMemoryEngine(
        HindsightProjectionConfig("http://memory.local"),
        private_alias_resolver=lambda _: ("alias",) if linked else (),
        private_source_resolver=sources,
    )
    assert memory.read_contact_context(request) == memory._empty_presence(request)
    assert not linked


def test_post_read_shield_drops_private_enrichment(monkeypatch):
    from eva.application import housemate_development

    blocked = False

    def enrich(memory, *_):
        nonlocal blocked
        blocked = True
        return replace(memory, preference_hint="Synthetic current hint")

    monkeypatch.setattr(housemate_development, "with_current_development", enrich)
    memory = HindsightMemoryEngine(
        HindsightProjectionConfig("http://memory.local"),
        development_projection=object(), private_shield=lambda: blocked,
    )
    query = _query()
    assert memory.read_contact_context(query) == memory._empty_presence(query)
    assert blocked
