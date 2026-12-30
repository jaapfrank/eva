"""Narrowing the revision lookup must preserve every authorization check."""
from tests.postgres.test_people_memory_overview import (
    NOW, _seed_learning, people_memory_engine, selected_private_case,  # noqa: F401
)


def test_independent_learning_records_skip_reference_index(selected_private_case, monkeypatch):
    case = selected_private_case
    _seed_learning(case, "one", seconds_ago=20)
    _seed_learning(case, "two", seconds_ago=10)

    def unexpected(*args):
        raise AssertionError("independent records do not require a reference lookup")

    monkeypatch.setattr(case.reader, "_reference_ids", unexpected)
    results = case.reader.selected_private_sources(case.query, (), now=NOW)
    assert len(results) == 2


def test_narrowed_and_unindexed_revision_reads_agree(selected_private_case, monkeypatch):
    case = selected_private_case
    parent = _seed_learning(case, "parent", seconds_ago=30)
    child = _seed_learning(case, "child", seconds_ago=20, previous=parent)
    unrelated = _seed_learning(case, "independent", seconds_ago=10)
    read_ids = case.reader._reference_ids
    keys = set()

    def track(*args):
        refs = read_ids(*args)
        keys.update(refs)
        return refs

    monkeypatch.setattr(case.reader, "_reference_ids", track)
    narrowed = case.reader.selected_private_sources(case.query, (), now=NOW)
    assert {key[1] for key in keys} == {parent.source_ref, child.source_ref}
    assert unrelated.source_ref not in {key[1] for key in keys}
    monkeypatch.setattr(case.reader, "_reference_ids", lambda *args: None)
    assert narrowed == case.reader.selected_private_sources(case.query, (), now=NOW)
    assert len(narrowed) == 3
