"""Host-selected read alternatives. Never interpret provider messages as actions."""
from __future__ import annotations

import re
from collections.abc import Collection, Sequence

from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from eva.providers.receipt_policies import receipt_policy

_API = "home_assistant_request"
_INVENTORY = "read_home_assistant_inventory"
_STATE = "read_home_assistant_state"
_ENTITY = re.compile(r"(light|switch|climate|sensor)\.[a-z0-9_]{1,140}")


def requires_read_grant(receipt: ConversationActionReceipt) -> bool:
    """Even a verified HTTP exchange can fail. The gate grants no alternative itself."""
    result = receipt.output.get("result")
    return (receipt.output.get("recoverable_read_error") is True
            or (receipt.call.name == _API and isinstance(result, dict) and result.get("success") is False))


def _failed_read(receipt: ConversationActionReceipt, source: str) -> bool:
    output = receipt.output
    proof = output.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    return (output.get("recoverable_read_error") is True
            and isinstance(evidence, dict) and evidence.get("operation_kind") == "read"
            and evidence.get("source") == source
            and (output.get("status") == "failed"
                 or (source == "home_assistant_api_read_error" and output.get("status") == "timed_out")))


def state_read_target(receipt: ConversationActionReceipt) -> str | None:
    if receipt.call.name != _API:
        return None
    policy = receipt_policy(receipt.call.name)
    return policy.state_read_target(receipt.call.arguments) if policy is not None else None


def failed_state_target(receipt: ConversationActionReceipt) -> str | None:
    """Only GETs of one entity's current state. Do not retry a refusal or a write."""
    args = receipt.call.arguments
    required = {"transport", "method", "body_json", "path", "response_pointer", "offset", "limit"}
    if (receipt.call.name != _API or not required <= args.keys() <= required | {"target_query"}
            or args["transport"] != "rest" or args["method"] != "GET" or args["body_json"] != ""
            or args.get("target_query", "") != "" or args["response_pointer"] not in ("", "/state")
            or type(args["offset"]) is not int or args["offset"] != 0
            or type(args["limit"]) is not int or not 1 <= args["limit"] <= 50):
        return None
    entity = state_read_target(receipt)
    if not entity or not _ENTITY.fullmatch(entity):
        return None
    if _failed_read(receipt, "home_assistant_api_read_error"):
        return entity
    result = receipt.output.get("result")
    if (receipt.output.get("status") == "verified" and isinstance(result, dict)
            and result.get("success") is False and result.get("request_sent", True) is True
            and result.get("http_status") in (404, 408, 500, 502, 503, 504)):
        return entity
    return None


def failed_inventory_target(receipt: ConversationActionReceipt) -> str | None:
    args = receipt.call.arguments
    query = args.get("query")
    if (receipt.call.name != _INVENTORY or not _failed_read(receipt, "home_assistant_inventory_read_error")
            or not isinstance(query, str) or not query.startswith("entity_id=")):
        return None
    target = query.removeprefix("entity_id=")
    # Inventory withholds arbitrary sensor states. Without an observed device
    # class there is no proof that a direct API read preserves that boundary.
    limit = args.get("limit", 50)
    if (not _ENTITY.fullmatch(target) or target.startswith("sensor.")
            or type(limit) is not int or not 1 <= limit <= 200
            or type(args.get("offset")) is not int
            or {k: v for k, v in args.items() if k != "limit"} != {
                "section": "entities", "domain": target.split(".")[0], "query": query,
                "fields": ["entity_id", "state"], "area_id": "", "offset": 0,
                "snapshot_sha256": "", "automation_ids": [],
            }):
        return None
    return target


def alternative_read(receipts: Sequence[ConversationActionReceipt],
                     available_actions: Collection[str]) -> ConversationActionCall | None:
    """Return one exact, independently authorized read for the last failure, never a new service."""
    if not receipts:
        return None
    receipt = receipts[-1]
    args = receipt.call.arguments
    target = failed_state_target(receipt)
    arguments: dict[str, JsonValue]
    if target:
        name = _INVENTORY
        arguments = {
            "section": "entities", "domain": target.split(".")[0], "query": "entity_id=" + target,
            "fields": ["entity_id", "state"], "area_id": "", "offset": 0, "limit": 1,
            "snapshot_sha256": "", "automation_ids": [],
        }
    elif target := failed_inventory_target(receipt):
        domain = target.split(".")[0]
        if _STATE in available_actions and domain in ("light", "switch"):
            name = _STATE
            arguments = {"target": target, "entity_kind": domain}
        else:
            # The worker may have only the inventory and the scoped REST route.
            name = _API
            policy = receipt_policy(name)
            if policy is None:
                return None
            arguments = policy.state_read_arguments(target)
    elif receipt.call.name == "use_connector_tool" and _failed_read(receipt, "mcp_gateway_read_error"):
        connector = receipt.output.get("connector_id")
        tool = receipt.output.get("tool_id")
        if (not isinstance(connector, str) or not isinstance(tool, str) or not tool
                or tool != args.get("tool_id") or tool.startswith("eva-stored-result:")):
            return None
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", connector):
            return None
        name = "discover_connector_tools"
        arguments = {"connector_id": connector}
    else:
        return None
    if name not in available_actions:
        return None
    call_id = "eva_alt_" + canonical_sha256([receipt.call.call_id, name, arguments])[:32]
    if name == _API and any(state_read_target(r) == target for r in receipts):
        return None
    if any(r.call.call_id.startswith("eva_alt_") or r.call.name == name and r.call.arguments == arguments
           for r in receipts):
        return None
    return ConversationActionCall(call_id, name, arguments)


def verification_read(turn, receipts: Sequence[ConversationActionReceipt],
                      available: Collection[str]) -> ConversationActionCall | None:
    """Read the exact effect once under the original turn's current grant."""
    from eva.application.guest_conversation import guest_turn
    from eva.application.direct_contact import after_unbound_turn
    if (not receipts or turn.audience.kind != "private_person" or guest_turn(turn)
            or turn.audience.principal_id != turn.principal_id or turn.project_id is not None
            or turn.conversation_id.startswith("telegram:-") or after_unbound_turn(turn.text)):
        return None
    last = receipts[-1]
    name = last.call.name
    if name not in available:
        return None
    select = getattr(receipt_policy(name), "write_readback_arguments", None)
    args = select(last) if callable(select) else None
    if not isinstance(args, dict) or not args:
        return None
    call_id = "eva_check_" + canonical_sha256([last.call.call_id, name, args])[:32]
    if any(row.call.call_id == call_id for row in receipts):
        return None
    return ConversationActionCall(call_id, name, args)


def recheck_alternative(actions, turn, receipts, call) -> None:
    """Check both grants after callbacks and just before dispatching the next step."""
    from eva.application.conversation import ConversationConflict
    available = actions.continuation_action_names(turn)
    if (receipts[-1].call.name not in available
            or (alternative_read(receipts, available) or verification_read(turn, receipts, available)) != call):
        raise ConversationConflict("read alternative is no longer authorized")
