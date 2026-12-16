"""Re-observe a single private, previously verified gateway read without a model."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from typing import cast

import sqlalchemy as sa

from eva.adapters.connectors.mcp_gateway import McpGatewayToolAdapter
from eva.adapters.postgres.connector_results import result_capture
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.external_conversation_tools import (
    PostgresExternalConversationTools,
)
from eva.adapters.postgres.operational_timeline import (
    PostgresOperationalTimeline,
    operational_events,
)
from eva.application.background_execution import background_execution_namespace
from eva.application.effect_verification import _pointer_tokens
from eva.application.guest_conversation import guest_turn
from eva.application.orchestration import AsyncToolPort
from eva.contracts.canonical_json import canonical_sha256


def _digest(evidence, pointer, arguments=None):
    """Select an exact RFC 6901 value from a complete, verified response."""
    result = evidence.get("observation") if isinstance(evidence, dict) else None
    if (not isinstance(result, dict) or evidence.get("source") != "mcp_gateway_read"
            or evidence.get("observation_sha256") != canonical_sha256(result)):
        raise ValueError("Missing or invalid gateway read evidence")
    if (result.get("ok", True) is not True or result.get("success", True) is not True
            or result.get("complete", True) is not True
            or result.get("contract") == "EvaStoredConnectorResult/v1"
            or result.get("status") in ("error", "failed", "unavailable", "partial", "truncated")
            or any(result.get(key) for key in ("error", "errors", "isError", "eva_mcp_read_error",
                                               "truncated", "partial", "has_more", "nextCursor", "next_cursor"))):
        raise ValueError("Incomplete or failed watch source")
    # A one-off read may auto-select a unique account. A recurring read must never
    # silently switch accounts after vault changes, even for an unrelated pointer.
    arguments = arguments or {}
    if "service_id" in arguments or "service_id" in result:
        service = arguments.get("service_id")
        if (not isinstance(service, str) or not service.strip() or result.get("service_id") != service
                or ("source_kind" in result and result["source_kind"] != arguments.get("kind"))):
            raise ValueError("A watch requires an explicit, matching service")
    for part in _pointer_tokens(pointer):
        if isinstance(result, dict) and part in result:
            result = result[part]
        elif (isinstance(result, list) and re.fullmatch(r"0|[1-9][0-9]*", part)
              and int(part) < len(result)):
            result = result[int(part)]
        else:
            raise ValueError("Invalid or missing watch selection")
    return canonical_sha256(result)


class WorkWatchSource:
    """The schedule stores hashes and a selector. Arguments stay in the original journal."""

    def __init__(self, engine, *, authority, gateway_factory, load_source_turn, authorize_turn=None):
        self.engine = engine
        self.authority = authority
        self.gateway_factory = gateway_factory
        self.load_source_turn = load_source_turn
        self.authorize_turn = authorize_turn
        self.timeline = PostgresOperationalTimeline(engine, authority.scope)

    def _authorize(self, turn):
        if (turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
                or guest_turn(turn) or turn.project_id is not None or turn.observation_binding is not None
                or turn.conversation_id.startswith(("initiative-task:", "voice:", "telegram:-"))
                or background_execution_namespace(turn) is not None):
            raise ValueError("A watch requires an original private owner turn")
        if (self.authority.authorize_turn(turn) is False
                or (self.authorize_turn is not None and self.authorize_turn(turn) is False)
                or self.authority.authorize_current(phase="observe", operation_kind="read") is False):
            raise ValueError("No current read authority")
        source = {key: getattr(turn, key) for key in
                  ("tenant_id", "installation_id", "principal_id", "conversation_id", "message_id")}
        source["audience"] = {"kind": "private_person", "principal_id": turn.principal_id}
        original = self.load_source_turn(source)
        journal = PostgresConversationJournal(self.engine, self.authority.scope)
        if (original.occurred_at != turn.occurred_at or original.audience != turn.audience
                or journal._ingress_data(original) != journal._ingress_data(turn)):
            raise ValueError("Source ingress differs")
        journal.ensure_running(turn)

    def _receipt(self, turn, name):
        e = operational_events.c
        data = e.payload["data"]
        scope = self.authority.scope
        with self.engine.connect() as conn:
            self.timeline._scope(conn)
            ids = conn.scalars(sa.select(e.thread_id).where(
                e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                e.event_type == "TOOL_REQUEST_ADMITTED", e.sequence == 1,
                data["principal_id"].astext == turn.principal_id,
                data["conversation_id"].astext == turn.conversation_id,
                data["source_message_id"].astext == turn.message_id,
                data["action_name"].astext == name, ~data.has_key("execution_namespace"),
            ).limit(2)).all()
        if len(ids) != 1:
            raise ValueError("Watch source is absent or ambiguous")
        _, events = self.timeline.load_with_events(ids[0])
        admission = events[0].payload["data"]
        last = events[-1].payload["data"]
        proof = last.get("proof") if isinstance(last, dict) else None
        if (events[-1].event_type != "STATE_VERIFIED" or not isinstance(proof, dict)
                or not isinstance(admission, dict) or "execution_namespace" in admission):
            raise ValueError("Watch source has no verified receipt")
        return ids[0], admission, proof.get("evidence")

    def _bind(self, turn, name, pointer):
        if (not isinstance(name, str) or not name or len(name) > 128 or name == "use_connector_tool"
                or not isinstance(pointer, str) or len(pointer) > 256):
            raise ValueError("Invalid watch selector")
        self._authorize(turn)
        thread, admission, evidence = self._receipt(turn, name)
        current = self.gateway_factory()
        spec = current._by_execute_name.get(admission.get("request_tool_name"))
        metadata = admission.get("receipt_output")
        step = admission.get("step_index", 0)
        if (type(step) is not int or step < 0 or not isinstance(metadata, dict)
                or spec is None or spec.operation_kind != "read" or spec.descriptor.name != name
                or metadata.get("transport") != "mcp_gateway"
                or metadata.get("catalog_sha256") != spec.execute_catalog_sha256
                or metadata.get("tool_configuration_sha256") != spec.configuration_sha256):
            raise ValueError("Watch source is not an active pinned read")
        # Narrow the new adapter to the one read, with a bounded transport timeout.
        config = current._config
        gateway = McpGatewayToolAdapter(replace(config, request_timeout_seconds=min(3, config.request_timeout_seconds)),
                                        (spec,))
        wrapper = PostgresExternalConversationTools(self.engine, gateway.planner(allow_unverified=True),
                                                     cast(AsyncToolPort, gateway))
        command = wrapper._request_from_admission(turn, name, admission, step, historical=True)
        if command.thread_id != thread or command.tool_configuration_sha256 != spec.configuration_sha256:
            raise ValueError("Watch origin differs")
        gateway._validate_request_binding(command, spec)
        digest = _digest(evidence, pointer, command.arguments)
        binding = canonical_sha256({"thread": thread, "admission": canonical_sha256(admission),
                                    "mandate": self.authority.configuration_sha256, "pointer": pointer,
                                    "gateway": config.base_url, "configuration": spec.configuration_sha256})
        return {"action_name": name, "pointer": pointer, "sha256": digest, "binding_sha256": binding}, gateway, command

    def pin(self, turn, action_name: str, pointer: str) -> dict:
        return self._bind(turn, action_name, pointer)[0]

    def observe(self, turn, pin: dict) -> str:
        if not isinstance(pin, dict) or not pin:
            raise ValueError("Expected a pinned watch source")
        expected, gateway, command = self._bind(turn, pin.get("action_name"), pin.get("pointer"))
        if expected != pin:
            raise ValueError("Watch pin differs from source")

        async def read():
            async with asyncio.timeout(7):
                await gateway.verify_catalog()
                self._authorize(turn)
                # No effect phase and no new capture or replay of the initial response.
                with result_capture(None):
                    proof = await gateway.observe(command, None)
                self._authorize(turn)
                if proof.disposition != "verified":
                    raise ValueError("Watch observation could not be verified")
                return _digest(proof.evidence, expected["pointer"], command.arguments)

        return asyncio.run(read())
