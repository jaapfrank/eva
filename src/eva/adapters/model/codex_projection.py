"""Build a bounded model request and a content-free measurement snapshot."""
from __future__ import annotations

import json
from typing import Any

import httpx2
from eva.contracts.canonical_json import canonical_json_bytes


def project_python(request: httpx2.Request, namespace_functions: bool) -> tuple[bytes, str | None, dict[str, Any]]:
    from eva.adapters.model.openai_codex_provider import CodexProviderError

    try:
        body = json.loads(request.content)
    except (httpx2.RequestNotRead, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CodexProviderError("configuration") from error
    allowed = {
        "include",
        "input",
        "instructions",
        "model",
        "parallel_tool_calls",
        "prompt_cache_key",
        "reasoning",
        "store",
        "stream",
        "text",
        "tool_choice",
        "tools",
    }
    if not isinstance(body, dict) or set(body) - allowed:
        raise CodexProviderError("configuration")
    if body.get("store") is not False or body.get("stream") is not True:
        raise CodexProviderError("configuration")
    if body.get("parallel_tool_calls") not in {None, False}:
        raise CodexProviderError("configuration")
    raw_input = body.get("input")
    if not isinstance(raw_input, list) or not raw_input:
        raise CodexProviderError("configuration")
    instructions: list[str] = []
    existing_instructions = body.get("instructions")
    if existing_instructions is not None:
        if not isinstance(existing_instructions, str) or not existing_instructions:
            raise CodexProviderError("configuration")
        instructions.append(existing_instructions)
    projected_input: list[dict[str, Any]] = []
    for item in raw_input:
        if not isinstance(item, dict):
            raise CodexProviderError("configuration")
        if set(item) == {"content", "role"}:
            content, role = item.get("content"), item.get("role")
            if not isinstance(content, str) or not content:
                raise CodexProviderError("configuration")
            if role == "system":
                instructions.append(content)
            elif role in {"user", "assistant"}:
                # SDK history includes assistant text before deferred tool results.
                # Preserve its role and position instead of rejecting a valid continuation.
                projected_input.append(
                    {"content": content, "role": role, "type": "message"}
                )
            else:
                raise CodexProviderError("configuration")
            continue
        if item.get("type") not in {"function_call", "function_call_output"}:
            raise CodexProviderError("configuration")
        projected_input.append(item)
    if not projected_input or not instructions:
        raise CodexProviderError("configuration")
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise CodexProviderError("configuration")
    body["input"] = projected_input
    body["instructions"] = "\n\n".join(instructions)
    body.pop("text", None)
    body["parallel_tool_calls"] = False
    body.setdefault("tool_choice", "auto" if tools else "none")
    body.setdefault("tools", tools)
    if namespace_functions:
        # Pydantic 2.37 only discovers flat function search results. Keep the
        # authorized ExternalToolset registered locally, and defer descriptions
        # at the provider boundary. No tool or execution authority is added.
        from eva.adapters.model.tool_namespaces import deferred_namespaces
        names = {tool["name"] for tool in tools if tool.get("type") == "function"}
        if names:
            body["tools"], namespaces = deferred_namespaces(tools)
            has_deferred = any(
                tool.get("defer_loading") is True
                or (tool.get("type") == "namespace" and any(
                    child.get("defer_loading") is True
                    for child in tool.get("tools", [])
                ))
                for tool in body["tools"]
            )
            if not has_deferred:
                body["tools"] = [
                    tool for tool in body["tools"] if tool.get("type") != "tool_search"
                ]
            elif not any(tool.get("type") == "tool_search" for tool in body["tools"]):
                body["tools"].insert(0, {"type": "tool_search"})
            for item in projected_input:
                if item.get("type") == "function_call" and item.get("name") in names:
                    if item["name"] in namespaces:
                        item["namespace"] = namespaces[item["name"]]
                    else:
                        item.pop("namespace", None)
    encoded = canonical_json_bytes(body)
    cache_key = body.get("prompt_cache_key")
    if cache_key is not None and (
        not isinstance(cache_key, str) or not 1 <= len(cache_key) <= 256
        or any(not 33 <= ord(char) <= 126 for char in cache_key)
    ):
        raise CodexProviderError("configuration")
    return encoded, cache_key, body


def project(request: httpx2.Request, namespace_functions: bool, projected: dict[str, Any] | None):
    import unicodedata
    from eva.adapters.local_tokenizer import native_text
    from eva.adapters.model.tool_namespaces import presentation_rules
    from eva.application.request_measurement import RequestShape
    from eva.contracts.base import (
        JSON_SAFE_INTEGER_MAX, MAX_COLLECTION_ITEMS, MAX_CONTRACT_BYTES, MAX_NESTING_DEPTH,
    )

    native = getattr(native_text(), "project_request", None)
    if native is not None and projected is None:
        try:
            raw = request.content
        except httpx2.RequestNotRead:
            raw = None
        if type(raw) is bytes:
            limits = (MAX_CONTRACT_BYTES, MAX_NESTING_DEPTH, MAX_COLLECTION_ITEMS, JSON_SAFE_INTEGER_MAX)
            rules = presentation_rules if namespace_functions else None
            result = native(raw, unicodedata.is_normalized, limits, rules)
            if result is not None:
                wire, key, model, characters, count, digests = result
                return wire, key, RequestShape(RequestShape.allowed_model(model), characters, count, digests)
    encoded, cache_key, body = project_python(request, namespace_functions)
    if projected is not None:
        projected.update(model=body.get("model"), tools=body["tools"], instructions=body["instructions"])
    return encoded, cache_key, RequestShape.from_body(body)
