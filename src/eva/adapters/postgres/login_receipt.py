"""Verify an owner's historical connection-card receipt without reopening the card."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import cast

import sqlalchemy as sa

from eva.adapters.connectors.mcp_gateway import _invocation_request_sha256
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import operational_events
from eva.adapters.postgres.work_watch_source import WorkWatchSource
from eva.application.connector_receipts import CONNECTOR_ACTION_NAME, parse_connector_arguments
from eva.application.conversation import ConversationActionCall
from eva.application.orchestration import AsyncToolPort
from eva.application.schema_validation import validate_schema_value
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.timestamps import parse_utc_timestamp

_CARD = "request_owner_connection"


@lru_cache(maxsize=1)
def _card_spec():
    # The skill registry only includes calculation-related tools. Use the same
    # sealed appliance catalog, never the description or hints of a remote tool.
    from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog
    from eva.providers.mcp_gateway import parse_mcp_gateway_catalog

    specs = parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))
    return next(s for s in specs if s.descriptor.name == _CARD and s.operation_kind == "invoke")


def _check_card(args, result):
    if (not isinstance(result, dict) or set(result) != {"ok", "status", "note_nl", "request"}
            or result["ok"] is not True or result["status"] != "connection_card_opened_on_stage"
            or not isinstance(result["note_nl"], str) or not isinstance(result["request"], dict)):
        raise ValueError("No verified connection card")
    card = result["request"]
    fields = {*args, "contract", "requested_at", "expires_epoch"}
    if (set(card) not in (fields, fields | {"request_id"})
            or card["contract"] != "EvaPendingConnectionRequest/v1"
            or any(card[key] != args[key] for key in ("service_id", "service_kind", "auth_mode"))
            or card["title"] != args["title"][:80] or card["instructions_nl"] != args["instructions_nl"][:400]
            or card["default_url"] != args["default_url"].strip()[:260]
            or not isinstance(card["requested_at"], str) or type(card["expires_epoch"]) is not int
            or card["expires_epoch"] <= parse_utc_timestamp(card["requested_at"]).timestamp()
            or ("request_id" in card and (not isinstance(card["request_id"], str)
                                         or not re.fullmatch("[0-9a-f]{32}", card["request_id"])))):
        raise ValueError("Connection card differs from its admission")


class LoginReceipts:
    """Only prove that the local host opened a card. Never infer a successful login."""

    def __init__(self, watch_source: WorkWatchSource):
        self.source = watch_source

    def _receipt(self, turn):
        # A turn can contain unrelated use_connector_tool actions. Select one
        # exact request across both routes, never the latest card in the chat.
        e = operational_events.c
        data = e.payload["data"]
        scope = self.source.authority.scope
        with self.source.engine.connect() as conn:
            self.source.timeline._scope(conn)
            ids = conn.scalars(sa.select(e.thread_id).where(
                e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
                e.event_type == "TOOL_REQUEST_ADMITTED", e.sequence == 1,
                data["principal_id"].astext == turn.principal_id,
                data["conversation_id"].astext == turn.conversation_id,
                data["source_message_id"].astext == turn.message_id,
                data["action_name"].astext.in_((_CARD, CONNECTOR_ACTION_NAME)),
                data["request_tool_name"].astext == _CARD, ~data.has_key("execution_namespace"),
            ).limit(2)).all()
        if len(ids) != 1:
            raise ValueError("Connection card is absent or ambiguous")
        return self.source._verified(ids[0])

    def _arguments(self, turn, name, admission, gateway, spec):
        meta = admission.get("receipt_output")
        args = admission.get("action_arguments")
        digest = spec.configuration_sha256
        if (not isinstance(args, dict) or not isinstance(meta, dict)
                or admission.get("request_tool_configuration_sha256") != digest
                or admission.get("observation_output_key") != "result"
                or meta.get("transport") != "mcp_gateway" or meta.get("operation_kind") != "invoke"
                or meta.get("external_state_verified") is not False
                or meta.get("catalog_sha256") != spec.execute_catalog_sha256
                or meta.get("tool_configuration_sha256") != digest):
            raise ValueError("Connection request lacks a sealed admission")
        if name == _CARD:
            if "connector_id" in meta or "tool_id" in meta:
                raise ValueError("Unexpected connector metadata")
            return args
        if self.source.registered is None or not isinstance(admission.get("action_call_id"), str):
            raise ValueError("Missing connection registry")
        registry = self.source.registered.registry
        token, args = parse_connector_arguments(ConversationActionCall(admission["action_call_id"], name, args))
        configured = registry._configured_record(turn)
        if (configured is None or token != f"{configured['connector_id']}:{digest}"
                or meta.get("tool_id") != token or meta.get("connector_id") != configured["connector_id"]):
            raise ValueError("Expected the configured host connector")
        current = registry.resolve_for_turn(turn, token)
        if (current.spec != spec or current.tool_id != token or current.config.base_url != gateway._config.base_url
                or current != registry.resolve_configuration(digest, phase="execute")):
            raise ValueError("Connection registry has changed")
        return args

    def resolve(self, turn, action_name: str) -> tuple[dict, dict, str]:
        if action_name not in (_CARD, CONNECTOR_ACTION_NAME):
            raise ValueError("Expected a connection card action")
        name, args, result, identity = self.find(turn)
        if name != action_name:
            raise ValueError("Connection card action differs")
        return args, result, identity

    def find(self, turn) -> tuple[str, dict, dict, str]:
        self.source._authorize(turn)
        thread, admission, evidence = self._receipt(turn)
        action_name = admission["action_name"]
        gateway = self.source.gateway_factory()
        spec = _card_spec()
        if gateway._by_execute_name.get(_CARD) != spec:
            raise ValueError("Connection tool is not the sealed host implementation")
        args = self._arguments(turn, action_name, admission, gateway, spec)
        validate_schema_value(args, spec.descriptor.input_schema, "arguments")
        wrapper = PostgresExternalConversationTools(
            self.source.engine, gateway.planner(allow_unverified=True), cast(AsyncToolPort, gateway))
        command = wrapper._request_from_admission(
            turn, action_name, admission, admission.get("step_index", 0), historical=True)
        gateway._validate_request_binding(command, spec)
        result = evidence.get("observation")
        if (not isinstance(result, dict) or command.thread_id != thread
                or command.tool_name != _CARD or command.arguments != args
                or evidence.get("source") != "mcp_gateway_invocation_response"
                or evidence.get("external_state_verified") is not False
                or evidence.get("invocation_request_sha256") != _invocation_request_sha256(command)
                or evidence.get("tool_configuration_sha256") != spec.configuration_sha256
                or evidence.get("observation_sha256") != canonical_sha256(result)):
            raise ValueError("Connection proof differs from its recorded invocation")
        _check_card(args, result)
        identity = canonical_sha256({"thread": thread, "admission": canonical_sha256(admission),
                                     "mandate": self.source.authority.configuration_sha256,
                                     "gateway": gateway._config.base_url, "evidence": canonical_sha256(evidence)})
        self.source._authorize(turn)
        return action_name, args, result, identity
