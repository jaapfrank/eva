"""One validated history, including protected anchors and failed observations."""

from hashlib import sha256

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
    return context.renderer()


def test_overlaps_preserve_current_anchors_and_uncertain_outputs(native):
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

    # Exact canonical wire bytes captured before retiring the source renderer.
    digests = (
        "33434b8f26351cd61e350a4d6358452b1a9f188f095b3efb7b09325bbfcecde3",
        "17bf9bedc2336f0ec5956c46d17f7e5100715be4fff63df9297a3573e5ae9e3d",
        "45f5889721852274c496ff5ca03828c2ebdbc91298e67095daafa67b670f017f",
        "378b3d5ab880dc7deb3de671c51dc03cf279250a2363a701191df3a68e8d7c61",
        "7a1a947c5b87b1b5c6869edb1f6cec497d184d7efbc5c3b5150fe712a97de1f6",
        "c9f291b89c70a5c11f8427da75b033f2faabf170d1605676629166e0e8fa878e",
    )
    for rows, expected in zip(histories, digests, strict=True):
        original = canonical_json_bytes([[r.output, r.call.arguments, r.model_output] for r in rows])
        assert sha256(canonical_json_bytes(phase_input(Model, rows))).hexdigest() == expected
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
