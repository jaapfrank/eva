"""Parity of the model-context plan with isolated, authorized fixture reads."""

from dataclasses import replace
from types import SimpleNamespace
import random

import pytest

from eva.adapters.model import receipt_context as context
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_authored_artifact_context import _latest, _raw, _version
from tests.model.test_catalogue_model_view import _coverage_pages, _working_note


@pytest.fixture
def native():
    engine = context.planner()
    if engine is None:
        pytest.skip("Build eva-dialogue-rs with CONTEXT_PLAN_VERSION=1")
    return engine


def test_native_plan_has_identical_wire_and_source_boundaries(native, monkeypatch):
    page, *_ = _coverage_pages()
    source = _version("Synthetic")
    first = page("first", limit=1300)
    second = page("second", offset=1100, limit=1200)
    # This read is covered only by the two earlier pages together.
    combined = page("combined", offset=800, limit=1400)
    scoped = page("distinct-pointer", pointer="/call/arguments", limit=1200)
    old = _working_note("old", 1, "Saved findings.")
    new = _working_note("new", 2, "Additional findings.")
    authored = source.page("observed")
    duplicate = source.page("duplicate")
    histories = (
        (first, second, combined, scoped, _latest()),
        (old, first, second, new, combined, scoped, _latest()),
        (source.write, source.read, authored, duplicate, new, _latest()),
        (old, first, _working_note("lost-id", 3, "Changed.", ids=("another",)), _latest()),
    )

    def render(engine, history, pressure):
        # Keep every other extension enabled, isolating the new planner.
        monkeypatch.setattr(context, "planner", lambda: engine)
        selected, note = Model._receipt_context_selection(
            history, defer_local_reads=pressure, archive_discovery_reads=True
        )
        return _raw(selected), note.encode(), Model._working_artifact_page_calls(history)

    for rows in histories:
        raw = _raw(rows)
        for pressure in (True, False):
            assert render(native, rows, pressure) == render(None, rows, pressure)
        assert _raw(rows) == raw


def test_plan_revision_and_checkpoint_gate_are_strict(native, monkeypatch):
    page, *_ = _coverage_pages()
    read = page("read", limit=50)
    actions = ("save_work_progress", "use_connector_tool")
    verified = _working_note("first", 1, "Observed.")
    invalid = replace(verified, output={**verified.output, "task_completion_verified": 0})
    # 0 == False and True == 1 are not protocol equivalences.
    assert native.saved_work_progress(invalid) is None
    assert native.saved_work_progress(_working_note("bool", True, "Invalid.")) is None
    assert native.saved_work_progress(_working_note("duplicate", 2, "", ids=("x", "x"))) is None
    assert native.research_checkpoint_due((verified,) + (read,) * 4, actions)
    assert not native.research_checkpoint_due((verified,) + (read,) * 3, actions)
    assert not native.research_checkpoint_due((verified,) + (read,) * 4 + (_latest(),), actions)
    rng = random.Random(631)
    monkeypatch.setattr(context, "planner", lambda: None)
    for _ in range(120):
        rows = tuple(_working_note(str(i), rng.choice([1, 2, 3, False, 4, -1]), "Progress.",
                                  ids=rng.choice([("a",), ("b",), ("b", "a"), (), ("a", "a")]))
                     for i in range(rng.randint(0, 7))) + (read,) * rng.randint(0, 6)
        assert native.progress_snapshots(rows) == context.progress_snapshots(rows)
        assert native.research_checkpoint_due(rows, actions) == context.research_checkpoint_due(rows, actions)
        for row in rows:
            assert native.saved_work_progress(row) == context.saved_work_progress(row)


def test_native_index_does_not_merge_ingresses_or_filter_layouts(native, monkeypatch):
    sources = [{"reader_tool_id": "read", "source_ingress_sha256": str(i) * 64,
                "source_version": "f" * 64} for i in range(2)]
    reads = [
        {"call_id": str(i), "source_index": i % 2, "selections": [
            {"pointer": "/λ/~0~1", "offset": i, "query": None, "limit": 1},
            {"json_filter": {"field": "/name", "equals": "é"}, "pointer": f"/{i % 5}"},
        ], "ranges": [{"pointer": "/λ/~0~1", "offset": i, "next_offset": i + 1, "selection_length": 600}]}
        for i in range(32)]
    monkeypatch.setattr(context, "planner", lambda: None)
    for sample in ([], reads[:1], reads):
        assert canonical_json_bytes(native.deferred_read_index(sources, sample, canonical_json_bytes)) == (
            canonical_json_bytes(Model._deferred_read_index(sources, sample)))


def test_adapter_failure_is_not_replayed(native, monkeypatch):
    page, *_ = _coverage_pages()
    rows = (page("one", limit=100), _latest())
    calls = []

    def interrupted(receipt, *, ancestor):
        calls.append((receipt.call.call_id, ancestor))
        raise RuntimeError("interrupted presentation")

    monkeypatch.setattr(Model, "_receipt_presentation", staticmethod(interrupted))
    with pytest.raises(RuntimeError, match="interrupted presentation"):
        Model._context_selection_rows(rows, set(), True, False)
    assert calls == [("one", True)]


def test_partial_or_future_planner_is_rejected(monkeypatch):
    engine = SimpleNamespace(
        INTERFACE_VERSION=2, CONTEXT_SELECTION_VERSION=1,
        receipt_slice_candidates=lambda: None, rank_working_reads=lambda: None,
    )
    monkeypatch.setattr(context, "import_module", lambda _: engine)
    assert context._load() is engine
    for version in (1, 2):
        engine.CONTEXT_PLAN_VERSION = version
        with pytest.raises(ImportError, match="context planner"):
            context._load()
