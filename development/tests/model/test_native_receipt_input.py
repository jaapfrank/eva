"""Fresh model-input projections with a single validation per action body."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json

import pytest

from eva.application import task_runtime
from eva.adapters.model.contracts import ConversationModelError
from eva.adapters.model.pydantic_conversation import PydanticConversationModel as Model
from eva.application import connector_receipts
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_authored_artifact_context import _latest, _version
from tests.model.test_preparation_efficiency import phase_input, preparation_case


@pytest.fixture
def native():
    return task_runtime.engine()


def test_native_input_projects_each_ancestor_once_and_rechecks_later_requests(native, monkeypatch):
    earlier, second, newest = preparation_case("wrapped-source")
    calls = []
    original = connector_receipts.ancestor_action_presentation

    def track(receipt, projection, *, compact_reader=False):
        calls.append(receipt.call.call_id)
        return original(receipt, projection, compact_reader=compact_reader)

    monkeypatch.setattr(connector_receipts, "ancestor_action_presentation", track)
    rows = (earlier, second, newest)
    body = phase_input(Model, rows)
    assert calls == [earlier.call.call_id, second.call.call_id]
    args, views = task_runtime.engine().receipt_pairs(Model, rows, canonical_json_bytes, sha256)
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


def test_native_pairs_preserve_latest_document_and_duplicate_call_boundaries(native):
    source = _version("Synthetic")
    page = source.page("page")
    cases = (
        (source.write, source.read, page, _latest()),
        (source.write, source.write),
        (source.read, source.write),
        preparation_case("short"),
        preparation_case("saved-artifact"),
    )
    # Exact canonical wire bytes captured before retiring the source encoder.
    digests = (
        "520ba508d2ed023ed4c7565327ea51172f071fac5dc508712aaba43978afa994",
        "c7b96a6d01a86398e57855feda23a5e80df721a6de5bc04615b3ae442c3afb28",
        "72dff1955b2729317d3f1e7e2f8d293a71ad29a87b58a8e86d811609eab8bf3b",
        "32eb1cb52c3d8a941619d1717a013c257acf179f8ec07eeb6d1c3c1cd012b6d7",
        "7a1a947c5b87b1b5c6869edb1f6cec497d184d7efbc5c3b5150fe712a97de1f6",
    )
    for rows, expected in zip(cases, digests, strict=True):
        body = phase_input(Model, rows)
        compact_size = len(canonical_json_bytes(body))
        # Expand only the repeated selection schema to compare against the
        # original wire bytes. All arguments, content and proof fields must match.
        schema_digests = {}
        for item in body["input"]:
            if item["type"] != "function_call_output":
                continue
            output = json.loads(item["output"])
            if "retained_action_body" not in output:
                continue
            schema = output["retained_action_body"]["reader"]["arguments_schema"]
            if "model_view_reference" in schema:
                assert schema["model_view_reference"] == "/retained_action_body/reader/arguments_schema"
                current, expanded_hash = schema_digests[schema["model_view_call_id"]]
                assert schema["value_sha256"] == current
                schema["value_sha256"] = expanded_hash
            elif "oneOf" in schema:
                current = sha256(canonical_json_bytes(schema)).hexdigest()
                single, batch = schema["oneOf"]
                selections = batch["properties"]["selections"]
                assert selections["items"] == {"$ref": "#/oneOf/0"}
                selections["items"] = single
                schema_digests[item["call_id"]] = (current, sha256(canonical_json_bytes(schema)).hexdigest())
            item["output"] = canonical_json_bytes(output).decode()
        expanded = canonical_json_bytes(body)
        assert sha256(expanded).hexdigest() == expected
        if rows[0] is source.write or rows[0] is source.read:
            assert compact_size < len(expanded)
        arguments, _ = task_runtime.engine().receipt_pairs(Model, rows, canonical_json_bytes, sha256)
        assert arguments[-1] == rows[-1].call.arguments
    assert task_runtime.engine().receipt_phase_input(Model, (), "Hello", canonical_json_bytes, sha256) == [
        {"content": "Hello", "role": "user", "type": "message"}
    ]
