"""Recognize one maintained filesystem public contract behind unchanged grants.

The old authority hash is never rewritten. Only the six already admitted Eva
workspace operations can recognize the exact public 2.2.0 signatures. The
maintained deployment separately pins the release; gateway configuration version
is not treated as an upstream package version. Runtime
argument/output validation continues to use the real new provider schemas.
"""
from __future__ import annotations

from typing import Any

from eva.application.task_runtime import engine

UPSTREAM_FILESYSTEM_VERSION = "2.2.0"
_LEGACY_TOOL_NAMES = frozenset(['create_directory', 'directory_tree', 'edit_file', 'get_file_info', 'list_allowed_directories', 'list_directory', 'list_directory_with_sizes', 'move_file', 'read_file', 'read_media_file', 'read_multiple_files', 'read_text_file', 'search_files', 'write_file'])


def _legacy(name: str) -> dict[str, Any]:
    write = name in {"write_file", "create_directory"}
    hints = {"openWorldHint": False, "readOnlyHint": not write}
    if write:
        hints.update(destructiveHint=name == "write_file", idempotentHint=True)
    schema = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"}
    fields: dict[str, Any] = {"path": {"type": "string"}}
    required = ["path"]
    if name == "read_text_file":
        for key, side in (("head", "first"), ("tail", "last")):
            fields[key] = {"description": f"If provided, returns only the {side} N lines of the file", "type": "number"}
    if name == "search_files":
        fields.update(pattern={"type": "string"}, excludePatterns={"default": [], "items": {"type": "string"}, "type": "array"})
        required.append("pattern")
    if name == "write_file":
        fields["content"] = {"type": "string"}
        required.append("content")
    return {
        "annotations": hints,
        "input_schema": {**schema, "properties": fields, "required": required},
        "output_schema": {**schema, "additionalProperties": False, "properties": {"content": {"type": "string"}},
                          "required": ["content"]},
    }


_LEGACY_SIGNATURES = {name: _legacy(name) for name in (
    "create_directory", "get_file_info", "list_directory", "read_text_file", "search_files", "write_file",
)}
_CURRENT_SIGNATURE_SHA256 = {'read_file': '201cfecb47a6db9eb34bd86c1c55724d63636ea651e9e2ab83df96427c666839', 'read_text_file': '201cfecb47a6db9eb34bd86c1c55724d63636ea651e9e2ab83df96427c666839', 'read_media_file': 'e0e3c8dc5ba8c5e38a998a4cdfe7c9d641bb5d1a0af4e4787ec5669dd0572ec8', 'read_multiple_files': 'e0f28dbfe4478234bfaf5043c22469c1b923e5e0fa1c8e35da4c70057ec5c924', 'write_file': '0be237edb57e32a6c04e0543eb309821d706caf10c9ee42f32fae9c3e13381a2', 'append_file': 'e209822e4c452f92c28d5e7093ec6359390c337d078c0883886644be8cdbdce7', 'edit_file': '4fee72b83b2033ce073ec516f29b2f162cd07facea8c31cc0607c1c192acff5a', 'create_directory': '53fb5789607b9aebd220aef5b627afb7a99e11ebf299bdb9ba64fecbda64e120', 'list_directory': '7146ed553bef574ba5dfb9014864130729a29503cc5e21c3f812fab7c7000d50', 'list_directory_with_sizes': 'fe378055d3feb20bd5ece2b5f569b4a4d9f5ffa91c9fbbb42ca42c3794b6dd00', 'directory_tree': '0588f73d7db222d6e39667722c77898ca5431db63afa0c90b53d5f53250a884a', 'move_file': '6b32d21cc4015eb8558dd7a39f75d5d3d60f955e7b17a46feaa19404011056e4', 'copy_file': 'f4b4b54bfd0299bc8d060294cbc7c5bf6cefc21764440e9a77471f685aba4e21', 'search_files': '366485d5005a71d46d82bfb752f6b6011b68c450fb6dd980fb6fde096b92acbb', 'get_file_info': '7146ed553bef574ba5dfb9014864130729a29503cc5e21c3f812fab7c7000d50', 'list_allowed_directories': 'b17c74c6026127917536099588bd7fbe6f69ab4b918d036a23c8979f657b1087'}


def compatible_filesystem_admission(
    *, row: dict[str, Any], rows: list[Any], selected: dict[str, Any],
    expected_sha256: str, admitted_schema: dict[str, Any], bindings: tuple[Any, ...],
) -> dict[str, Any] | None:
    """Return the identical old admission only for a known compatible domain.

    This is a recognition rule, not a new catalog, version negotiation, or an
    authority grant. Unknown vendor signatures and partially refreshed groups
    remain rejected by the caller's existing sealed-hash check.
    """
    return engine().mcp_filesystem(row, rows, selected, expected_sha256, admitted_schema, bindings,
                                   _LEGACY_TOOL_NAMES, _LEGACY_SIGNATURES, _CURRENT_SIGNATURE_SHA256)
