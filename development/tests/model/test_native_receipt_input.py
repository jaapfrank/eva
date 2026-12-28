"""Fresh model-input projections with a single validation per action body."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from eva.adapters.model import receipt_context as context
from eva.adapters.model.contracts import ConversationModelError
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from eva.application import connector_receipts
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_authored_artifact_context import _latest, _version
from tests.model.test_preparation_efficiency import phase_input, preparation_case


@pytest.fixture
def native():
    if (engine := context.input_engine()) is None:
        pytest.skip("Build eva-dialogue-rs with RECEIPT_INPUT_VERSION=1")
    return engine


def test_native_input_projects_each_ancestor_once_and_rechecks_later_requests(native, monkeypatch):
    earlier, second, newest = preparation_case("wrapped-source")
    calls = []
    original = connector_receipts.ancestor_action_presentation

    def track(receipt, projection):
        calls.append(receipt.call.call_id)
        return original(receipt, projection)

    monkeypatch.setattr(connector_receipts, "ancestor_action_presentation", track)
    rows = (earlier, second, newest)
    body = phase_input(Model, rows)
    assert calls == [earlier.call.call_id, second.call.call_id]
    args, views = context.input_pairs(Model, rows)
    assert calls == [earlier.call.call_id, second.call.call_id] * 2
    for i, (arguments, output) in enumerate(zip(args, views, strict=True)):
        assert canonical_json_bytes(arguments) == body["input"][2 * i + 1]["arguments"].encode()
        assert canonical_json_bytes(output) == body["input"][2 * i + 2]["output"].encode()

    forged = deepcopy(earlier.model_output)
    assert isinstance(forged, dict)
    projection = forged["ancestor_model_projection"]
    assert isinstance(projection, dict)
    source = projection["source"]
    assert isinstance(source, dict)
    source["receipt_sha256"] = "0" * 64
    with pytest.raises(ConversationModelError, match="retained action body projection differs"):
        phase_input(Model, (replace(earlier, model_output=forged), second, newest))
    assert calls == [earlier.call.call_id, second.call.call_id] * 2 + [earlier.call.call_id]


def test_native_pairs_preserve_latest_document_and_duplicate_call_boundaries(native, monkeypatch):
    source = _version("Synthetic")
    page = source.page("page")
    for rows in (
        (source.write, source.read, page, _latest()),
        (source.write, source.write),
        (source.read, source.write),
        preparation_case("short"),
        preparation_case("saved-artifact"),
    ):
        monkeypatch.setattr(context, "input_engine", lambda: None)
        expected = phase_input(Model, rows)
        monkeypatch.setattr(context, "input_engine", lambda: native)
        assert canonical_json_bytes(phase_input(Model, rows)) == canonical_json_bytes(expected)
        arguments, _ = context.input_pairs(Model, rows)
        assert arguments[-1] == rows[-1].call.arguments
    assert context.phase_input(Model, (), "Hello") == [
        {"content": "Hello", "role": "user", "type": "message"}
    ]


def test_partial_or_future_input_extension_fails_at_import(monkeypatch):
    module = SimpleNamespace(
        INTERFACE_VERSION=2, CONTEXT_SELECTION_VERSION=1, RECEIPT_INDEX_VERSION=1,
        RECEIPT_RENDER_VERSION=1, receipt_slice_candidates=lambda: None,
        rank_working_reads=lambda: None, ReceiptIndex=lambda: None, literal_view=lambda: None,
        receipt_projection=lambda: None, render_receipts=lambda: None, referenced_calls=lambda: None,
    )
    monkeypatch.setattr(context, "import_module", lambda _: module)
    assert context._load() is module
    for version in (1, 2):
        module.RECEIPT_INPUT_VERSION = version
        with pytest.raises(ImportError, match="receipt input library"):
            context._load()
