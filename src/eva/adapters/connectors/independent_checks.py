"""Restrict a blocked task's remaining checks to its own evidence and files."""
from __future__ import annotations

import re
from typing import Any, cast

from eva.adapters.postgres.programming_actions import CALL, WRITE, programming_tool_name
from eva.application.connector_receipts import (
    CONNECTOR_ACTION_NAME as CONNECTOR, READER_PREFIX, ancestor_action_presentation, parse_connector_arguments,
)
from eva.application.conversation import ConversationConflict
from eva.application.outcome_learning import receipt_failures
from eva.contracts.canonical_json import canonical_sha256, decode_json_bytes

_HOME = {"read_home_assistant_inventory", "read_home_assistant_state", "read_home_assistant_history"}
_READER = re.compile(re.escape(READER_PREFIX) + r"[0-9a-f]{64}:([0-9a-f]{64})")


def _manifest_id(value):
    if not isinstance(value, dict) or value.get("contract") != "EvaStoredConnectorResult/v1":
        return None
    reader = value.get("reader")
    if (value.get("stored_complete") is not True or value.get("external_state_verified") is not False
            or not isinstance(reader, dict) or reader.get("action") != CONNECTOR):
        return None
    token = reader.get("tool_id")
    match = _READER.fullmatch(token) if isinstance(token, str) else None
    return token if match and match[1] == value.get("sha256") else None


def _reader_ids(receipt):
    # Top-level captures only. Nested response fields, instructions and previews
    # never grant access. ConnectorResults rechecks owner, execution and digest.
    if receipt.call.name not in {CONNECTOR, "save_workspace_document"} or receipt.output.get("source") == "stored_connector_result":
        return
    if receipt.call.name == CONNECTOR:
        if token := _manifest_id(receipt.output.get("result")):
            yield token, ""
    body = (receipt.model_output or {}).get("ancestor_model_projection")
    if isinstance(body, dict) and body.get("contract") == "EvaRetainedActionBodyModelView/v1":
        ancestor_action_presentation(receipt, body)
        token = _manifest_id(body.get("manifest"))
        if token and receipt.call.name == CONNECTOR and receipt.output.get("result") is not None:
            yield token, "/output/result"
        if token and receipt.call.name == "save_workspace_document" and isinstance(receipt.call.arguments.get("content"), str):
            yield token, "/call/arguments/content"


def _program_args(call):
    if call.name == WRITE:
        return call.arguments
    if call.name != CALL or set(call.arguments) != {"tool_name", "arguments_json"}:
        return {}
    raw = call.arguments["arguments_json"]
    try:
        return decode_json_bytes(raw.encode(), maximum_bytes=65536) if isinstance(raw, str) else {}
    except (ValueError, RecursionError):
        return {}


def _local_read(call):
    try:
        token, args = parse_connector_arguments(call)
    except ConversationConflict:
        return None
    if not _READER.fullmatch(token):
        return None
    selections = args.get("selections") if set(args) == {"selections"} else [args]
    if not isinstance(selections, list) or not 1 <= len(selections) <= 8:
        return None
    from eva.adapters.postgres.connector_results import ConnectorResults, ConnectorSelectionError
    try:
        for item in selections:
            ConnectorResults._validate_selection(item)
    except ConnectorSelectionError:
        return None
    checked = cast(list[dict[str, Any]], selections)
    if sum(s["limit"] for s in checked) > 8192:
        return None
    return token, checked


def _page(page, digest, selection):
    return (isinstance(page, dict) and page.get("contract") == "EvaStoredConnectorPage/v1"
            and page.get("external_state_verified") is False and page.get("sha256") == digest
            and page.get("found") is True and isinstance(page.get("text"), str)
            and page.get("pointer") == selection["pointer"]
            and page.get("json_filter") == selection.get("json_filter")
            and type(page.get("offset")) is int and page["offset"] >= selection["offset"]
            and (page["offset"] == selection["offset"] if selection["query"] is None
                 else page["text"].startswith(selection["query"][:selection["limit"]]))
            and len(page["text"]) <= selection["limit"]
            and bool(page["text"].strip()) and page.get("matched_items", 1) != 0)


def useful_read(receipt):
    """Check actual content as well as dispatch. A page is evidence of stored data only."""
    if receipt.output.get("status") != "verified" or receipt_failures(receipt):
        return False
    if receipt.call.name == CALL:
        value = receipt.output.get("programming_result")
        if not isinstance(value, dict) or value.get("isError") is not False:
            return False
        if "content" not in value:
            return isinstance(value.get("text"), str) and bool(value["text"].strip())
        content = value["content"]
        return (isinstance(content, list) and bool(content)
                and all(isinstance(item, dict) and item.get("type") == "text"
                        and isinstance(item.get("text"), str) and item["text"].strip() for item in content))
    if receipt.call.name != CONNECTOR:
        return receipt.call.name in _HOME
    local = _local_read(receipt.call)
    result = receipt.output.get("result")
    if (not local or receipt.output.get("source") != "stored_connector_result"
            or receipt.output.get("external_state_verified") is not False
            or not isinstance(result, dict)):
        return False
    digest = local[0].rsplit(":", 1)[1]
    if result.get("contract") == "EvaStoredConnectorPages/v1":
        pages = result.get("pages")
        return (result.get("sha256") == digest and result.get("external_state_verified") is False
                and isinstance(pages, list) and len(pages) == len(local[1])
                and all(_page(p, digest, selection) for p, selection in zip(pages, local[1])))
    return len(local[1]) == 1 and _page(result, digest, local[1][0])


class IndependentChecks:
    def __init__(self, receipts, available):
        self.readers, self.files, self.seen = {}, set(), set()
        self.blocked_only = False
        choices = set()
        for r in receipts:
            name = r.call.name
            if name in _HOME or name == "home_assistant_request":
                choices.update(_HOME)
            if name == CONNECTOR:
                local = _local_read(r.call)
                if local:
                    self.seen.update((local[0], canonical_sha256(item)) for item in local[1])
            if r.output.get("status") != "verified" or receipt_failures(r):
                continue
            self.readers.update(_reader_ids(r))
            if name not in {WRITE, CALL}:
                continue
            args = _program_args(r.call)
            path = args.get("path")
            if (not isinstance(path, str) or not path.startswith("/workspace/")
                    or not all(part not in ("", ".", "..") for part in path.split("/")[2:])):
                continue
            if programming_tool_name(r.call) == "read_file":
                self.files.discard(path)
            elif (programming_tool_name(r.call) == "write_file"
                  and isinstance(r.output.get("programming_result"), dict)
                  and r.output["programming_result"].get("isError") is False):
                self.files.add(path)
        if self.files:
            choices.add(CALL)
        if self.readers:
            choices.add(CONNECTOR)
        self.names = choices.intersection(available)

    def permits(self, call):
        if call.name not in self.names:
            return False
        if call.name == CONNECTOR:
            local = _local_read(call)
            if not local or local[0] not in self.readers:
                return False
            token, selections = local
            root = self.readers[token]
            keys = {(token, canonical_sha256(item)) for item in selections}
            return (len(keys) == len(selections) and keys.isdisjoint(self.seen)
                    and all(item["pointer"] == root or item["pointer"].startswith(root + "/")
                            for item in selections))
        if call.name == CALL:
            args = _program_args(call)
            return (programming_tool_name(call) == "read_file" and set(args) == {"path"}
                    and isinstance(args["path"], str) and args["path"] in self.files)
        return call.name in _HOME

    def duplicate(self, call, receipts):
        # Files and pages are already checked by path/version and decoded selection.
        return call.name in _HOME and any(r.call.name == call.name and r.call.arguments == call.arguments
                                          for r in receipts)

    def after_check(self, receipt, completed):
        if receipt.call.name not in self.names:
            return set()
        # A fresh selection can advance one pending analysis step. It cannot
        # verify an external effect or lift the existing delivery blocker.
        local = receipt.call.name == CONNECTOR
        if local and not self.permits(receipt.call):
            return set()
        self.blocked_only = not (useful_read(receipt) and (local or completed([receipt])))
        if self.blocked_only:
            # Empty pages or a refused selection may explain one blocker.
            # Unbound or wrongly hashed answers are never grounds for progress.
            data = receipt.output
            key = _local_read(receipt.call)
            result = data.get("result")
            if not (key and data.get("source") == "stored_connector_result"
                    and data.get("external_state_verified") is False
                    and (data.get("status") == "selection_invalid" or (
                        data.get("status") == "verified" and isinstance(result, dict)
                        and result.get("contract") in {"EvaStoredConnectorPage/v1", "EvaStoredConnectorPages/v1"}
                        and result.get("sha256") == key[0].rsplit(":", 1)[1]))):
                return set()
        return {"save_work_progress"}

    def guidance(self):
        parts = []
        if CALL in self.names:
            parts.append("use_programming_tool mag alleen read_file met uitsluitend path voor een in deze "
                         "opdracht geschreven bestand. Controleer de inhoud. Dit bewijst geen installatie.")
        if CONNECTOR in self.names:
            parts.append("use_connector_tool mag alleen een nieuwe lokale selectie uit een eerder bewaard "
                         "resultaat lezen. Gebruik het exacte eva-stored-result tool_id en arguments_json met "
                         "pointer, offset, limit en query. Lees uit een bewaarde actie uitsluitend /output/result "
                         "of bij een opgeslagen document /call/arguments/content. Dit is geen actuele externe controle. "
                         "Bij een lege of ongeldige selectie mag je alleen die stap als geblokkeerd bewaren.")
        return " ".join(parts)


def progress_advances(before, steps, blocked_only=False):
    """One new finding may resolve one open item. Preserve every existing blocker."""
    updated = {step["id"]: step for step in steps}
    if updated.keys() != before.keys() or len(updated) != len(steps):
        return False
    changes = [(old, updated[key]) for key, old in before.items() if old != updated[key]]
    if len(changes) != 1:
        return False
    old, new = changes[0]
    return (old["state"] in {"pending", "working"} and old.get("title") == new.get("title")
            and (new["state"] == "blocked" or not blocked_only and new["state"] == "done") and bool(str(new.get("evidence") or "").strip()))
