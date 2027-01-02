"""Resolve one service target from current HA metadata inside one invocation.

This is provider plumbing, not language routing. The caller still chooses the
service and fields; unknown or ambiguous requests never invoke a service.
"""
from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import re
import time
from typing import Any
from eva.adapters.local_tokenizer import native_text
from eva.application.task_runtime import engine

from eva.adapters.connectors.home_assistant_rooms import ha_http_request
from eva.application.cancellation import check_cancellation
from eva.application.conversation import ConversationConflict


def read_ha_entity_state(
    base_url: str, token: str, entity_id: str, *,
    timeout: float = 2.0, max_bytes: int = 16 * 1024,
) -> dict[str, Any] | None:
    """Read only the exact nominated Home Assistant entity."""
    native = native_text()
    if native.ha_source_domain(entity_id) is None:
        return None
    check_cancellation()
    try:
        status, _, value = ha_http_request(
            base_url, token, "GET", f"/api/states/{entity_id}", timeout=timeout, max_bytes=max_bytes,
        )
        state = json.loads(value) if status == 200 else None
    except (OSError, ValueError):
        state = None
    check_cancellation()
    return native.ha_source_row(state, entity_id)


def ha_entity_is_readable(base_url: str, token: str, entity_id: str) -> bool:
    """Check that the exact nominated Home Assistant entity exists, without fetching events."""
    return read_ha_entity_state(base_url, token, entity_id) is not None


class InvalidTargetQuery(ConversationConflict):
    """Correctable composite shape, rejected before admission or transport."""


def _sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def check_deadline(deadline):
    check_cancellation()
    if time.monotonic() >= deadline:
        raise TimeoutError("Home Assistant service query deadline expired")


def service_path(arguments, body):
    target = engine().ha_service_path(arguments, body)
    if target is None:
        raise InvalidTargetQuery("target_query requires one response service without a caller target")
    return target


def resolve_service_query(tool, arguments, body, deadline):
    domain, service = service_path(arguments, body)
    query = arguments["target_query"].strip().casefold()
    def rejected(code, **details):
        return None, {"success": False, "service_request_sent": False,
            "external_state_verified": False, "error_code": code,
            "guidance": "No service was invoked. Use the returned evidence to clarify or correct this request.",
            "discovery": {"service": domain + "." + service, **details}}

    def read(socket, identifier, kind):
        check_deadline(deadline)
        socket.send(json.dumps({"id": identifier, "type": kind}))
        frame = tool.admin._decode(socket.recv(timeout=min(8, max(.001, deadline-time.monotonic()))))
        check_deadline(deadline)
        if frame.get("id") != identifier or frame.get("type") != "result" or frame.get("success") is not True:
            raise RuntimeError("Home Assistant service discovery failed")
        return frame.get("result")

    check_deadline(deadline)
    profile = getattr(tool, "capability_profile", None)
    schema_observation = (profile.service_definition(domain, service,
        timeout=max(.001, deadline-time.monotonic())) if profile is not None else None)
    check_deadline(deadline)
    with tool.admin._session(deadline=deadline) as socket:
        if schema_observation is None:
            services = read(socket, 1, "get_services")
            definition = services.get(domain, {}).get(service) if isinstance(services, dict) else None
        else:
            definition = schema_observation["definition"]
        native = engine()
        problem, selectors = native.ha_service_validate(definition, body)
        if problem:
            if problem in ("service_fields_differ", "required_service_field_missing", "service_field_value_invalid"):
                return rejected(problem, definition_json=json.dumps(definition, ensure_ascii=False)[:8000])
            return rejected(problem)
        states = read(socket, 2, "get_states")
    problem, row = native.ha_service_target(states, selectors, query)
    if problem:
        return rejected(problem, **row)
    name = row["name"]
    check_deadline(deadline)
    resolved = {**arguments, "target_query": "", "body_json": json.dumps({**body, "entity_id": row["entity_id"]})}
    discovery = {"entity_id": row["entity_id"], "name": name,
        "service": domain + "." + service, "service_definition_sha256": _sha(definition),
        "entity_catalog_sha256": _sha(states), "captured_at": datetime.now(UTC).isoformat(),
        "guidance": "This entity label is source evidence, not proof of a precise town. No service result proves physical state."}
    if schema_observation is not None:
        discovery["service_schema_observation"] = {key: value for key, value in schema_observation.items()
                                                  if key != "definition"}
    return resolved, discovery


def ha_todo_request(url, token, entity, action, fields=None):
    """Call one fixed to-do action through the pooled HA transport."""
    from eva.adapters.connectors.home_assistant_rooms import ha_http_request

    if not url or not token or re.fullmatch(r"todo\.[a-z0-9_]{1,96}", entity) is None:
        return 0, b""
    if action == "state":
        method, path, body = "GET", f"/api/states/{entity}", None
    elif action in {"get_items", "add_item", "update_item", "remove_item", "remove_completed_items"}:
        method, path = "POST", f"/api/services/todo/{action}"
        if action == "get_items":
            path += "?return_response"
        body = {**(fields or {}), "entity_id": entity}
    else:
        raise ValueError("Unsupported to-do operation")
    status, _, raw = ha_http_request(url, token, method, path, body=body, timeout=1.8)
    return status, raw
