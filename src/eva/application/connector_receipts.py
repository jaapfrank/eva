"""Pure wire parsing and presentation for already retained connector results."""

import hashlib
import json

from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.contracts.base import JsonValue, validate_json_value
from eva.application.task_runtime import engine

CONNECTOR_ACTION_NAME = "use_connector_tool"
CONNECTOR_ARGUMENT_MAX_BYTES = 65_536
READER_PREFIX = "eva-stored-result:"
MODEL_INLINE_BOUND = 8192
_RESULT_BOUND = 65536
LEGACY_SOURCE_RESPONSE_FIELDS = ("success", "http_status", "truncated", "selection_error",
                                "request_sent", "response_sha256", "external_state_verified")
SOURCE_RESPONSE_FIELDS = (*LEGACY_SOURCE_RESPONSE_FIELDS,
                          "section", "area_id", "domain", "captured_at", "snapshot_sha256",
                          "offset", "total", "has_more", "next_offset", "selected_fields", "absent_fields", "page_size")


def _unique_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    output: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in output:
            raise ValueError("duplicate argument key")
        output[key] = value
    return output


def parse_connector_arguments(call: ConversationActionCall) -> tuple[str, dict[str, JsonValue]]:
    if call.name != CONNECTOR_ACTION_NAME or set(call.arguments) != {"tool_id", "arguments_json"}:
        raise ConversationConflict("connector tool call has invalid fields")
    tool_id, raw = call.arguments["tool_id"], call.arguments["arguments_json"]
    if (
        not isinstance(tool_id, str) or not tool_id.strip() or len(tool_id) > 240
        or not isinstance(raw, str) or not 2 <= len(raw.encode("utf-8")) <= CONNECTOR_ARGUMENT_MAX_BYTES
    ):
        raise ConversationConflict("connector tool arguments are invalid")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise ValueError("arguments must be an object")
        validate_json_value(value)
    except (ValueError, TypeError, RecursionError) as error:
        raise ConversationConflict("connector arguments_json must be one valid JSON object") from error
    return tool_id, value


def _single_selection_schema():
    return {"type": "object", "additionalProperties": False,
            "required": ["pointer", "offset", "limit", "query"],
            "properties": {
                "pointer": {"type": "string", "maxLength": 2048,
                            "description": "JSON pointer to an existing value; empty selects the root, otherwise start with /."},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 8192},
                "query": {"type": ["string", "null"], "minLength": 1, "maxLength": 256,
                          "description": "Exact text search from offset; null reads directly."}}}


def _legacy_selection_schema():
    return {"description": "Read one selection, or 1..8 selections from the same saved result. "
            "For a batch the sum of all requested limits must be at most 8192 characters. "
            "The complete output and recorded receipt must each fit 65536 UTF-8 bytes; "
            "reduce selection lengths if needed. No selection invokes an external connector.",
            "oneOf": [_single_selection_schema(),
                {"type": "object", "additionalProperties": False, "required": ["selections"],
                 "properties": {"selections": {"type": "array", "minItems": 1, "maxItems": 8,
                                               "items": _single_selection_schema()}}}]}


def selection_schema():
    schema = _legacy_selection_schema()
    filtered = _single_selection_schema()
    filtered["properties"]["json_filter"] = {
        "type": "object", "additionalProperties": False,
        "required": ["field", "equals"], "properties": {
            "field": {"type": "string", "maxLength": 2048,
                      "description": "JSON pointer within each array item; empty compares the item."},
            "equals": {"type": ["string", "integer", "boolean", "null"], "maxLength": 256}},
        "description": "Select all array items with this exact scalar field value BEFORE character pagination. "
                       "If pointer selects JSON text, decode that text once. Missing fields do not match. "
                       "Use source_items/matched_items and has_more to check completeness; this makes no API call."}
    schema["oneOf"][0] = filtered
    schema["oneOf"][-1]["properties"]["selections"]["items"] = filtered
    schema["description"] += (
        " Optional json_filter selects relevant JSON-array records locally from the COMPLETE saved source, "
        "including arrays stored as JSON text. Offsets/limits still count characters in the selected JSON.")
    return schema


def encode_connector_result(value):
    validate_json_value(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def source_response(observation, *, legacy=False):
    """Expose the same bounded fields to current views and historical validators."""
    keys = LEGACY_SOURCE_RESPONSE_FIELDS if legacy else SOURCE_RESPONSE_FIELDS
    return {key: observation[key] for key in keys if key in observation}


def retained_source_navigation(observation):
    """Expose only bounded navigation already bound by the original receipt.

    This decorates the ephemeral outer model view, never stored manifests or
    source bytes. A nested reader and its pointer must remain paired.
    """
    inner = observation.get("source_response_manifest")
    pointer = observation.get("source_response_pointer")
    guidance = observation.get("source_response_guidance")
    if (not isinstance(inner, dict)
            or inner.get("contract") != "EvaStoredConnectorResult/v1"
            or inner.get("stored_complete") is not True
            or inner.get("external_state_verified") is not False
            or not isinstance(pointer, str) or not pointer.startswith("/")
            or len(pointer) > 512
            or not isinstance(guidance, str) or len(guidance) > 2048):
        return None
    reader = inner.get("reader")
    if (not isinstance(reader, dict) or reader.get("action") != "use_connector_tool"
            or not isinstance(reader.get("tool_id"), str)):
        return None
    reference = engine().connector_reader_parts(reader["tool_id"], READER_PREFIX)
    if reference is None or reference[1] != inner.get("sha256"):
        return None
    navigation = {"reader": {key: reader[key] for key in ("action", "tool_id")},
                  "pointer": pointer, "guidance": guidance}
    return navigation if len(encode_connector_result(navigation)) <= 4096 else None


def stored_result_manifest(identifier, output, raw, digest):
    reader = READER_PREFIX + identifier + ":" + digest
    return {"contract": "EvaStoredConnectorResult/v1", "stored_complete": True,
        "sha256": digest, "byte_length": len(raw), "external_state_verified": False,
        "preview": raw.decode()[:2048], "has_more": True,
        "reader": {"action": "use_connector_tool", "tool_id": reader,
            "arguments_schema": selection_schema(),
            "arguments_json": json.dumps({"pointer": "/text" if isinstance(output.get("text"), str) else "",
                "offset": 0, "limit": 8192, "query": None}),
            "instructions": "Read saved bytes locally. pointer is a JSON pointer; offset/limit count characters. Optional query searches within the selected value from offset. For multiple passages, use {selections: [...]} with 1..8 selections and sum(limit) <= 8192. No connector is invoked."}}


def retained_action_body(receipt):
    return {"call": {"call_id": receipt.call.call_id, "name": receipt.call.name,
                     "arguments": receipt.call.arguments}, "output": receipt.output}


def _document_reference(content, reader_id, pointer):
    if not isinstance(content, str):
        return None
    raw = content.encode("utf-8")
    if len(raw) <= MODEL_INLINE_BOUND:
        return None
    return {"model_view_encoding": "retained_document_content_v1",
            "original_content_sha256": hashlib.sha256(raw).hexdigest(),
            "byte_length": len(raw), "reader_tool_id": reader_id, "pointer": pointer}


def ancestor_action_presentation(receipt, projection, *, compact_reader=False):
    """Validate a host-produced rendering against the untouched receipt bytes."""
    body = retained_action_body(receipt)
    manifest = projection.get("manifest") if isinstance(projection, dict) else None
    source = projection.get("source") if isinstance(projection, dict) else None
    native = engine()
    reader = manifest.get("reader") if isinstance(manifest, dict) else None
    reference = native.connector_reader_parts(reader.get("tool_id"), READER_PREFIX) if isinstance(reader, dict) else None
    if (not isinstance(projection, dict) or set(projection) != {"contract", "source", "manifest"}
            or projection["contract"] != "EvaRetainedActionBodyModelView/v1"
            or not isinstance(source, dict) or not native.connector_source_identity(source) or source["observation_key"] != "action_body"
            or not native.connector_source_matches(source, receipt)
            or not isinstance(manifest, dict)
            or manifest.get("contract") != "EvaStoredConnectorResult/v1"
            or manifest.get("stored_complete") is not True
            or manifest.get("external_state_verified") is not False
            or manifest.get("preview") != "" or manifest.get("preview_omitted") is not True
            or reference is None
            or manifest["reader"].get("action") != "use_connector_tool"
            or manifest["reader"].get("arguments_schema") not in (
                _legacy_selection_schema(), selection_schema())):
        raise ConversationConflict("retained action body projection differs")
    identifier = reference[0]
    raw = encode_connector_result(body)
    expected = stored_result_manifest(identifier, body, raw, hashlib.sha256(raw).hexdigest())
    # Old immutable receipts retain the exact schema with which they were sealed.
    expected["reader"]["arguments_schema"] = manifest["reader"]["arguments_schema"]
    expected.update(preview="", preview_omitted=True)
    if manifest != expected:
        raise ConversationConflict("retained action body manifest differs")
    # Keep the semantic request and selector visible. Only a large document
    # content field needs a retained-byte reference; raw call arguments stay intact.
    arguments = receipt.call.arguments
    reader_id = manifest["reader"]["tool_id"]
    if receipt.call.name == "save_workspace_document":
        ref = _document_reference(arguments.get("content"), reader_id, "/call/arguments/content")
        if ref is not None:
            arguments = {**arguments, "content": ref}
    if (receipt.call.name == "use_connector_tool"
            and isinstance(arguments.get("arguments_json"), str)):
        try:
            nested = json.loads(arguments["arguments_json"])
        except (TypeError, ValueError):
            nested = None
        content = nested.get("content") if isinstance(nested, dict) else None
        proof = receipt.output.get("proof")
        expected, observed = (proof.get("expected"), proof.get("observed")) if isinstance(proof, dict) else (None, None)
        if isinstance(nested, dict) and isinstance(expected, dict) and expected == observed and expected.get("content") == content:
            ref = _document_reference(content, reader_id, "/call/arguments/arguments_json")
            if ref is not None:
                # The exact original JSON string remains readable through the bound body.
                ref.update(source_encoding="json_string_v1", content_key="content")
                arguments = {**arguments, "arguments_json": json.dumps({**nested, "content": ref},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
    if receipt.call.name == "use_connector_tool" and receipt.output.get("source") == "stored_connector_result":
        # A local page is already bounded. Keep its text and next offset visible;
        # wrapping it again would force the model to reread what it just read.
        reader, _ = parse_connector_arguments(receipt.call)
        reference = native.connector_reader_parts(reader, READER_PREFIX)
        if (reference is None or not native.connector_local_pages(receipt.output, reference[1])
                or len(encode_connector_result(receipt.output)) > _RESULT_BOUND):
            raise ConversationConflict("retained local page contract or bound differs")
        return arguments, receipt.output
    output = {key: receipt.output[key] for key in (
        "contract", "durable", "status", "source", "operation_kind", "external_state_verified")
        if key in receipt.output}
    # The full manifest/source above remains the validation and raw-read boundary.
    # The older model view need not repeat its audit fields or reader instructions.
    reader = {key: value for key, value in manifest["reader"].items()
              if key not in {"arguments_json", "instructions"}}
    if compact_reader:
        # Only the ephemeral model schema may refer back to its first branch.
        # Both sealed schema versions define exactly the same item twice.
        schema = reader["arguments_schema"]
        single, batch = schema["oneOf"]
        items = batch["properties"]["selections"]
        if items["items"] == single:
            selections = {**items, "items": {"$ref": "#/oneOf/0"}}
            reader["arguments_schema"] = {**schema, "oneOf": [
                single, {**batch, "properties": {"selections": selections}}]}
    model_manifest = {key: value for key, value in manifest.items()
                      if key not in {"has_more", "preview", "preview_omitted"}}
    output.update(retained_action_body={**model_manifest, "reader": reader},
        model_view_encoding="retained_ancestor_action_body_v1",
        source_receipt_sha256=source["receipt_sha256"])
    for key in ("result", "inventory"):
        observation = receipt.output.get(key)
        if isinstance(observation, dict):
            output["source_response"] = source_response(observation)
    return arguments, output

