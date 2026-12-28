"""One validated history, including protected anchors and failed observations."""

from types import SimpleNamespace

import pytest

from eva.adapters.model import receipt_context as context
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_catalogue_model_view import (
    _coverage_pages, action, household_receipt, receipt,
)
from tests.model.test_preparation_efficiency import phase_input, preparation_case


@pytest.fixture
def native():
    if (engine := context.renderer()) is None:
        pytest.skip("Build eva-dialogue-rs with RECEIPT_RENDER_VERSION=1")
    return engine


def test_overlaps_preserve_current_anchors_and_uncertain_outputs(native, monkeypatch):
    page, *_ = _coverage_pages()
    source = page("source", limit=2400)
    overlap = page("overlap", offset=200, limit=1200)
    tail = page("tail", offset=2200, limit=1400)
    exact = action("latest", {"status": "verified", "result": overlap.output["result"]})
    uncertain = action("pending", {"status": "needs_help",
        "nested": [{"model_view_call_id": "overlap"}], "stop_requested": True})
    mixed = (source, overlap, tail)
    histories = (
        (*mixed, exact), (*mixed, uncertain), (*mixed, source),
        (*mixed, action("inventory", household_receipt()), action("tools", receipt())),
        preparation_case("saved-artifact"), preparation_case("wrapped-source"),
    )

    def render(engine, rows):
        monkeypatch.setattr(context, "renderer", lambda: engine)
        return canonical_json_bytes(phase_input(Model, rows))

    for rows in histories:
        original = canonical_json_bytes([[r.output, r.call.arguments, r.model_output] for r in rows])
        # Only the history renderer changes. The same index and codec run in
        # both passes, as on a rolling upgrade from the previous release.
        assert render(None, rows) == render(native, rows)
        assert original == canonical_json_bytes([[r.output, r.call.arguments, r.model_output] for r in rows])
    assert Model._receipt_model_views((*mixed, exact))[-1]["result"]["model_view_call_id"] == "overlap"


def test_projected_history_is_validated_once_per_receipt(native, monkeypatch):
    rows = preparation_case("wrapped-source")
    present = Model._receipt_presentation
    seen = []

    def record(receipt, *, ancestor=False):
        seen.append((receipt.call.call_id, ancestor))
        return present(receipt, ancestor=ancestor)

    monkeypatch.setattr(Model, "_receipt_presentation", staticmethod(record))
    Model._receipt_model_views(rows)
    assert seen == [(row.call.call_id, i + 1 < len(rows)) for i, row in enumerate(rows)]


def test_index_failure_is_not_replayed(native):
    rows = preparation_case("wrapped-source")
    calls = []

    def reject(value):
        calls.append(value)
        raise ValueError("invalid canonical value")

    with pytest.raises(ValueError, match="invalid canonical value"):
        native.render_receipts(rows, tuple(r.output for r in rows), True, reject, None)
    assert len(calls) == 1


def test_incomplete_renderer_fails_at_load_time(monkeypatch):
    engine = SimpleNamespace(
        INTERFACE_VERSION=2, CONTEXT_SELECTION_VERSION=1, RECEIPT_INDEX_VERSION=1,
        receipt_slice_candidates=lambda: None, rank_working_reads=lambda: None,
        ReceiptIndex=lambda: None, literal_view=lambda: None,
    )
    monkeypatch.setattr(context, "import_module", lambda _: engine)
    assert context._load() is engine
    engine.RECEIPT_RENDER_VERSION = 1
    with pytest.raises(ImportError, match="receipt renderer"):
        context._load()
