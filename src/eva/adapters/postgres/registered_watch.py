"""Rebind a verified connector read without invoking discovery or starting a browser."""

from dataclasses import replace
from typing import cast

from eva.adapters.connectors.mcp_gateway import McpGatewayToolAdapter, _project_arguments
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.mcp_connector_registry import PostgresMcpConnectorRegistry
from eva.application.connector_receipts import CONNECTOR_ACTION_NAME, parse_connector_arguments
from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.application.orchestration import AsyncToolPort
from eva.application.schema_validation import validate_schema_value
from eva.contracts.canonical_json import canonical_sha256


class RegisteredWatch:
    """Only current host-approved read contracts can be polled, never invocation hints."""

    def __init__(self, registry: PostgresMcpConnectorRegistry):
        self.registry = registry

    def _active(self, turn, admission):
        metadata = admission.get("receipt_output")
        args = admission.get("action_arguments")
        call_id = admission.get("action_call_id")
        if (admission.get("action_name") != CONNECTOR_ACTION_NAME or "execution_namespace" in admission
                or admission.get("observation_output_key") != "result" or not isinstance(call_id, str)
                or not isinstance(args, dict) or not isinstance(metadata, dict)):
            raise ValueError("Expected an original connector admission")
        if (admission.get("principal_id") != turn.principal_id
                or admission.get("conversation_id") != turn.conversation_id
                or admission.get("source_message_id") != turn.message_id):
            raise ConversationConflict("Watch connector admission belongs to another turn")
        tool_id, arguments = parse_connector_arguments(ConversationActionCall(call_id, CONNECTOR_ACTION_NAME, args))
        current = self.registry.resolve_for_turn(turn, tool_id)
        spec = current.spec
        digest = spec.configuration_sha256
        if (spec.operation_kind != "read" or current.tool_id != tool_id
                or admission.get("request_tool_name") != spec.execute_tool_name
                or admission.get("request_tool_configuration_sha256") != digest
                or metadata != {"connector_id": current.connector_id, "tool_id": tool_id,
                                "transport": "mcp_gateway", "catalog_sha256": spec.execute_catalog_sha256,
                                "tool_configuration_sha256": digest}):
            raise ValueError("Expected an active read for the original connector")
        # 'observe' permits recovery against historical generations. A poll is a
        # fresh read, so require a unique live binding even after a refresh.
        if self.registry.resolve_configuration(digest, phase="execute") != current:
            raise ValueError("Connector binding differs")
        registration = {"tool_id": tool_id, "gateway": current.config.base_url,
                        "allow_plain_http": current.config.allow_plain_http,
                        "admission_sha256": canonical_sha256(admission)}
        configured = self.registry._configured_record(turn)
        if configured is None or configured["connector_id"] != current.connector_id:
            record = self.registry._record(current.connector_id)
            self.registry._require_active(record)
            registration.update(registration_sha256=record["registration_sha256"],
                                generation=len(record.get("_previous_generations", ())) + 1)
        return current, arguments, registration

    def resolve(self, turn, admission):
        current, arguments, registration = self._active(turn, admission)
        spec, config = current.spec, current.config
        gateway = McpGatewayToolAdapter(replace(config, request_timeout_seconds=min(3, config.request_timeout_seconds)),
                                        (spec,))
        wrapper = PostgresExternalConversationTools(
            self.registry._timeline._engine, gateway.planner(allow_unverified=True), cast(AsyncToolPort, gateway))
        command = wrapper._request_from_admission(
            turn, CONNECTOR_ACTION_NAME, admission, admission.get("step_index", 0), historical=True)
        gateway._validate_request_binding(command, spec)
        validate_schema_value(arguments, spec.descriptor.input_schema, "arguments")
        expected = canonical_sha256(_project_arguments(arguments, spec.execute_argument_bindings))
        if expected != canonical_sha256(command.arguments) or expected != canonical_sha256(command.observation_arguments):
            raise ValueError("Connector arguments differ from the original read")
        return gateway, spec, command, registration

    def recheck(self, turn, admission, registration_binding):
        _, _, current = self._active(turn, admission)
        if canonical_sha256(current) != canonical_sha256(registration_binding):
            raise ValueError("Connector registration changed since the original read")
