"""Registered watches bind a real owner receipt to one active host-verified read."""

import asyncio
import hashlib
import json
from contextlib import AbstractContextManager
from dataclasses import replace
from typing import cast

import pytest
from tests.connectors.test_mcp_gateway import _gateway, _read_spec, _spec
from tests.postgres.test_mcp_connector_registry import _catalog
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_work_watch_source import _fixture

from eva.adapters.connectors.mcp_gateway import McpGatewayConfig
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.mcp_connector_registry import PostgresMcpConnectorRegistry
from eva.adapters.postgres.registered_watch import RegisteredWatch
from eva.adapters.postgres.work_watch_source import WorkWatchSource
from eva.application.connector_receipts import CONNECTOR_ACTION_NAME
from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.application.orchestration import AsyncToolPort
from eva.contracts.canonical_json import canonical_sha256
from eva.providers.mcp_discovery import McpDiscoveryToolAdapter
from eva.providers.mcp_gateway import McpGatewayProviderSettings

_ENDPOINT = "https://service.example.test/mcp"


def _registry(engine, source, url, configured=()):
    authority = source.authority
    settings = None
    if configured:
        owner = hashlib.sha256(authority.owner_principal_id.encode()).hexdigest()
        settings = McpGatewayProviderSettings(url, "fixture-secret", True, configured, (owner,))
    return PostgresMcpConnectorRegistry(
        engine, authority.scope, authority.owner_principal_id,
        McpGatewayConfig(url, "fixture-secret", allow_plain_http=True),
        authority.authorize_turn, authority.authorize_current, configured_catalog=settings)


def _read(engine, registry, turn, tool_id, key):
    adapter = McpDiscoveryToolAdapter(registry)
    route = PostgresExternalConversationTools(engine, adapter.planner(), cast(AsyncToolPort, adapter))
    call = ConversationActionCall("read-2", CONNECTOR_ACTION_NAME,
        {"tool_id": tool_id, "arguments_json": json.dumps({key: "synthetic-payload"})})
    assert route.execute(turn, call, step_index=2).output["status"] == "verified"


def _registered_catalog():
    # The admitted name 'path' is projected to the provider's 'message'.
    spec = _read_spec()
    row = _catalog()["tools"][0]
    for phase in ("execute", "observe"):
        row[phase + "_tool_name"] = spec.execute_tool_name
        row[phase + "_catalog_name"] = spec.execute_catalog_name
        row[phase + "_catalog_sha256"] = spec.execute_catalog_sha256
        row[phase + "_argument_bindings"] = [{"argument_name": "path", "provider_name": "message"}]
    return {"contract": spec.contract, "tools": [row]}


def test_only_the_original_registered_read_survives_and_generation_changes_block(database, tmp_path):
    with cast(AbstractContextManager, _gateway()) as (url, handler):
        source, turn, _ = _fixture(database, tmp_path, "registered-watch", url, _read_spec())
        registry = _registry(database, source, url)
        catalog = _registered_catalog()
        registry.register(turn, "documents", _ENDPOINT, "gateway-1", catalog, {})
        tool_id = registry.discover(turn, "documents")["tools"][0]["tool_id"]
        _read(database, registry, turn, tool_id, "path")
        thread, admission, evidence = source._receipt(turn, CONNECTOR_ACTION_NAME)
        assert evidence["source"] == "mcp_gateway_read"
        watch = RegisteredWatch(registry)
        gateway, spec, command, binding = watch.resolve(turn, admission)
        assert command.thread_id == thread and spec.operation_kind == "read"
        assert gateway._config.request_timeout_seconds <= 3
        assert "fixture-secret" not in json.dumps(binding) and "synthetic-payload" not in json.dumps(binding)
        watch.recheck(turn, admission, binding)
        assert len(handler.calls) == 1
        asyncio.run(gateway.verify_catalog())
        assert asyncio.run(gateway.observe(command, None)).evidence["observation"] == evidence["observation"]
        assert handler.calls[0]["params"] == handler.calls[1]["params"]
        for changes in (
            {"execution_namespace": "background-work:" + "0" * 64},
            {"request_tool_name": "other"},
            {"request_tool_configuration_sha256": "0" * 64},
            {"receipt_output": dict(admission["receipt_output"], connector_id="other")},
            {"action_arguments": dict(admission["action_arguments"], arguments_json='{"path":"other"}')},
            {"request_arguments": {"message": "other"}, "request_observation_arguments": {"message": "other"}},
        ):
            with pytest.raises(ValueError):
                watch.resolve(turn, dict(admission, **changes))
        with pytest.raises(ConversationConflict):
            watch.resolve(replace(turn, message_id="other"), admission)
        with pytest.raises(ConversationConflict):
            watch.recheck(replace(turn, message_id="other"), admission, binding)
        source.registered = watch
        pin = source.pin(turn, CONNECTOR_ACTION_NAME, "/text")
        assert pin["tool_id"] == tool_id
        registry.refresh(turn, "documents", _ENDPOINT, "gateway-2", catalog, {})
        with pytest.raises(ValueError):
            source.observe(turn, pin)
        with pytest.raises(ValueError):
            watch.recheck(turn, admission, binding)
        registry.revoke(turn, "documents")
        with pytest.raises(ConversationConflict):
            watch.resolve(turn, admission)
        assert len(handler.calls) == 2


def test_configured_catalog_read_works_but_matching_invocation_hints_and_effects_are_denied(database, tmp_path):
    with cast(AbstractContextManager, _gateway()) as (url, handler):
        source, turn, _ = _fixture(database, tmp_path, "configured-watch", url, _read_spec())
        invoke = replace(_read_spec(), contract="EvaMcpGatewayProvider/v4", operation_kind="invoke")
        assert handler.catalog[0]["annotations"]["readOnlyHint"] is True
        registry = _registry(database, source, url, (_read_spec(), invoke, _spec()))
        cid = registry.inventory(turn)[0]["connector_id"]
        read, *unsafe = registry.discover(turn, cid)["tools"]
        _read(database, registry, turn, read["tool_id"], "message")
        _, admission, _ = source._receipt(turn, CONNECTOR_ACTION_NAME)
        watch = RegisteredWatch(registry)
        _, _, _, binding = watch.resolve(turn, admission)
        watch.recheck(turn, admission, binding)
        integrated = WorkWatchSource(database, authority=source.authority, registered=watch,
                                     gateway_factory=source.gateway_factory, load_source_turn=source.load_source_turn)
        pin = integrated.pin(turn, CONNECTOR_ACTION_NAME, "/text")
        assert pin["sha256"] == canonical_sha256("synthetic-payload")
        with pytest.raises(ValueError):
            integrated.observe(turn, dict(pin, tool_id=unsafe[0]["tool_id"]))
        assert integrated.observe(turn, pin) == pin["sha256"]
        assert handler.calls[0]["params"] == handler.calls[1]["params"]
        for tool in unsafe:
            data = dict(admission, action_arguments=dict(admission["action_arguments"], tool_id=tool["tool_id"]),
                        request_tool_configuration_sha256=tool["configuration_sha256"],
                        receipt_output=dict(admission["receipt_output"], tool_id=tool["tool_id"],
                                            tool_configuration_sha256=tool["configuration_sha256"]))
            with pytest.raises(ValueError):
                watch.resolve(turn, data)
        source.authority.stop(turn)
        with pytest.raises(ConversationConflict):
            watch.recheck(turn, admission, binding)
        with pytest.raises(ConversationConflict):
            integrated.observe(turn, pin)
        assert len(handler.calls) == 2
