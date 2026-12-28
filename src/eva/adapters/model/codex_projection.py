"""Build the model request and its content-free counters in one native pass."""
from __future__ import annotations

import json
from typing import Any
import unicodedata

import httpx2


def _adapt_sdk_input(raw: bytes, native, rules, limits):
    """Normalize unusual SDK envelopes. Only Rust can produce an accepted request."""
    from eva.adapters.model.openai_codex_provider import CodexProviderError
    from eva.contracts.canonical_json import canonical_json_bytes

    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CodexProviderError("configuration") from error
    if not isinstance(body, dict):
        raise CodexProviderError("configuration")

    # The discarded SDK text settings can carry floats. Older clients also
    # represent false as numeric zero. json.loads handles BOMs and UTF-16/32.
    body.pop("text", None)
    if body.get("parallel_tool_calls") == 0:
        body["parallel_tool_calls"] = False
    tools = body.get("tools")
    if rules and isinstance(tools, list):
        # Preserve the SDK's field diagnostics for malformed tool definitions.
        names = {t["name"] for t in tools if t.get("type") == "function"}
        if names:
            for tool in tools:
                if tool.get("type") == "namespace":
                    for child in tool.get("tools", ()):
                        child.get("defer_loading")

    # Many system messages may collapse into one instruction. The input can
    # therefore exceed the output bounds. Revalidate the actual wire in that case.
    size, depth, items, integer = limits
    count = items
    for collection in (body.get("input"), tools):
        if isinstance(collection, list):
            count = max(count, len(collection))
    try:
        compact = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    except UnicodeEncodeError:
        canonical_json_bytes(body)  # Detailed Unicode diagnostic.
        raise
    scan = (max(size, len(compact)), depth, count, integer)
    result = native(compact, unicodedata.is_normalized, scan, rules)
    if result is None:
        canonical_json_bytes(body)  # Preserve detailed size, type and Unicode errors.
        raise CodexProviderError("configuration")
    if scan != limits:
        canonical_json_bytes(json.loads(result[0]))
    return result


def project(request: httpx2.Request, namespace_functions: bool, projected: dict[str, Any] | None):
    from eva.adapters.local_tokenizer import native_text
    from eva.adapters.model.openai_codex_provider import CodexProviderError
    from eva.adapters.model.tool_namespaces import presentation_rules
    from eva.application.request_measurement import RequestShape
    from eva.contracts.base import (
        JSON_SAFE_INTEGER_MAX, MAX_COLLECTION_ITEMS, MAX_CONTRACT_BYTES, MAX_NESTING_DEPTH,
    )

    try:
        raw = request.content
    except httpx2.RequestNotRead as error:
        raise CodexProviderError("configuration") from error
    limits = (MAX_CONTRACT_BYTES, MAX_NESTING_DEPTH, MAX_COLLECTION_ITEMS, JSON_SAFE_INTEGER_MAX)
    rules = presentation_rules if namespace_functions else None
    native = native_text().project_request
    result = native(raw, unicodedata.is_normalized, limits, rules)
    if result is None:
        result = _adapt_sdk_input(raw, native, rules, limits)
    wire, key, model, characters, count, digests = result
    if projected is not None:
        body = json.loads(wire)
        projected.update(model=body.get("model"), tools=body["tools"], instructions=body["instructions"])
    return wire, key, RequestShape(RequestShape.allowed_model(model), characters, count, digests)
