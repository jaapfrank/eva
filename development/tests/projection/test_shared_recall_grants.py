"""Shared provider results use current evidence, never a permission from before the read."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.projection import hindsight
from eva.adapters.projection.hindsight import HindsightMemoryScopeError
from tests.projection.test_hindsight import _household_memory_fixture


@pytest.fixture
def shared(monkeypatch):
    state = SimpleNamespace()
    owner, _, query, grants, metadata = _household_memory_fixture("http://test.invalid", state)
    row = state.group_recall_response["results"][0]
    rows = [{**row, "id": f"shared-{i}", "metadata": dict(metadata)} for i in range(6)]
    reads = []

    def resolve(*, principal_id, household_id, now):
        assert household_id == query.audience.household_id
        reads.append(principal_id)
        return grants.get(principal_id)

    fetch = Mock(return_value=rows)
    monkeypatch.setattr(owner, "_active_household_consent_resolver", SimpleNamespace(active_reference=resolve))
    monkeypatch.setattr(owner, "ensure_bank", lambda *_: "test-bank")
    monkeypatch.setattr(owner, "_recall_response", fetch)
    monkeypatch.setattr(owner, "_recall_query_variants", lambda text, **_: (text,))
    monkeypatch.setattr(hindsight, "_bounded_recall_query", lambda text: text)
    monkeypatch.setattr(hindsight, "_LOGGER", SimpleNamespace(isEnabledFor=lambda _: False))
    return SimpleNamespace(owner=owner, query=query, grants=grants, fetch=fetch, rows=rows,
                           reads=reads, actor=query.principal_id, source=metadata["principal_id"])


def test_identical_source_grants_are_checked_together_only_after_each_provider_read(shared):
    c = shared
    result = c.owner.recall_for_presence(c.query)
    assert [f.fact_id for f in result.confirmed_facts] == [f"hindsight:shared-{i}" for i in range(6)]
    assert c.reads == [c.actor, c.source, c.actor]
    c.fetch.assert_called_once()
    c.grants.pop(c.source)
    assert c.owner.recall_for_presence(c.query).confirmed_facts == ()
    assert c.reads == [c.actor, c.source, c.actor] * 2
    assert c.fetch.call_count == 2


def test_replaced_operation_and_broken_provenance_cannot_borrow_the_previous_grant(shared):
    c = shared
    c.rows[1]["metadata"]["consent_operation_id"] = "household-consent:replaced"
    result = c.owner.recall_for_presence(c.query)
    assert [f.fact_id for f in result.confirmed_facts] == [f"hindsight:shared-{i}" for i in (0, 2, 3, 4, 5)]
    assert c.reads == [c.actor, c.source, c.source, c.source, c.actor]
    c.rows[-1]["metadata"]["evidence_ref"] = "different:conversation:message"
    with pytest.raises(HindsightMemoryScopeError, match="cross-scope provenance"):
        c.owner.recall_for_presence(c.query)


@pytest.mark.parametrize("who", ["source", "actor"])
def test_revocation_during_callback_discards_the_shared_projection(shared, monkeypatch, who):
    c = shared
    monkeypatch.setattr(hindsight, "_LOGGER", SimpleNamespace(isEnabledFor=lambda _: True))
    monkeypatch.setattr(c.owner, "_log_selection", lambda *_: c.grants.pop(getattr(c, who)))
    result = c.owner.recall_for_presence(c.query)
    assert result.confirmed_facts == () and not result.recall.selected
    assert c.reads.count(getattr(c, who)) == 2
