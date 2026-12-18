"""Private card provenance through a loopback appliance and a disposable journal."""

import json
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from typing import cast

import pytest
from tests.connectors.test_mcp_gateway import _gateway
from tests.postgres.test_registered_watch import _registry
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_work_watch_source import _fixture

from eva.adapters.connectors.mcp_gateway import McpGatewayToolAdapter
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.login_receipt import LoginReceipts, _card_spec, _check_card
from eva.adapters.postgres.registered_watch import RegisteredWatch
from eva.application.connector_receipts import CONNECTOR_ACTION_NAME
from eva.application.conversation import ConversationActionCall, ConversationConflict, GroundedReply
from eva.application.orchestration import AsyncToolPort
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub, dispatch_hub_tool, gateway_tool_rows
from eva.providers.mcp_discovery import McpConnectorRegistry, McpDiscoveryToolAdapter

_NAME = "request_owner_connection"
_ARGS = {"service_id": "test_source", "title": "Synthetic", "service_kind": "rest_api",
         "default_url": "https://example.invalid", "auth_mode": "api_key",
         "instructions_nl": "Gebruik uitsluitend het koppelvak."}


@contextmanager
def _card_gateway(root, monkeypatch):
    hub = UniversalIntegrationHub(root)

    def post(self):
        if self.path != "/rpc":
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append(body)
        params = body["params"]
        assert body["method"] == "tools/call" and params["name"] == _NAME
        result = dispatch_hub_tool(hub, _NAME, params["arguments"])
        self._json({"jsonrpc": "2.0", "id": body["id"], "result": {
            "isError": False, "structuredContent": result, "content": []}})

    with monkeypatch.context() as patch, cast(AbstractContextManager, _gateway()) as (url, handler):
        patch.setattr(handler, "catalog", [row for row in gateway_tool_rows() if row["name"] == _NAME])
        patch.setattr(handler, "do_POST", post)
        yield url, handler, hub


def _open(route, turn, token=None, step=1, args=None):
    data: dict = args or _ARGS
    name = _NAME
    if token:
        name, data = CONNECTOR_ACTION_NAME, {"tool_id": token, "arguments_json": json.dumps(data)}
    call = ConversationActionCall(f"card-{step}", name, data)
    receipt = route.execute(turn, call, step_index=step)
    assert receipt.output["status"] == "verified"
    result = receipt.output["result"]
    assert isinstance(result, dict)
    return cast(dict, result)


@pytest.mark.parametrize("alias", [False, True])
def test_original_receipt_outlives_later_private_turn_without_opening_a_new_card(database, tmp_path, monkeypatch, alias):
    with _card_gateway(tmp_path, monkeypatch) as (url, handler, hub):
        source, turn, route = _fixture(database, tmp_path, f"card-receipt-{int(alias)}", url, _card_spec())
        name, token = _NAME, None
        if alias:
            registry = _registry(database, source, url, (_card_spec(),))
            source.registered = RegisteredWatch(registry)
            adapter = McpDiscoveryToolAdapter(cast(McpConnectorRegistry, registry))
            route = PostgresExternalConversationTools(database, adapter.planner(), cast(AsyncToolPort, adapter))
            cid = registry.inventory(turn)[0]["connector_id"]
            token = registry.discover(turn, cid)["tools"][0]["tool_id"]
            name = CONNECTOR_ACTION_NAME
        receipts = LoginReceipts(source)
        with pytest.raises(ValueError):
            receipts.resolve(turn, name)
        first = _open(route, turn, token)
        args, result, identity = receipts.resolve(turn, name)
        assert receipts.find(turn) == (name, args, result, identity)
        assert args == _ARGS and result == first and result["request"]["service_id"] == args["service_id"]
        assert len(identity) == 64 and len(handler.calls) == 1
        journal = PostgresConversationJournal(database, source.authority.scope)
        journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id, "Geopend.", (),
                                                 "2026-09-10T09:00:01Z", "fixture"))
        later = replace(turn, message_id="next", occurred_at="2026-09-10T09:01:00Z")
        journal.admit(later)
        _open(route, later, token, args=dict(_ARGS, service_id="other_source"))
        pending = hub.pending_file.read_bytes()
        assert receipts.resolve(later, name)[2] != identity
        assert receipts.resolve(turn, name) == (args, first, identity)
        assert receipts.find(turn) == (name, args, result, identity)
        assert pending == hub.pending_file.read_bytes()
        for other in ("use_vault_service", _NAME if alias else CONNECTOR_ACTION_NAME):
            with pytest.raises(ValueError):
                receipts.resolve(turn, other)
        with pytest.raises((ValueError, ConversationConflict)):
            receipts.resolve(replace(turn, text="Different request"), name)
        if alias:
            source.registered = None
            with pytest.raises(ValueError):
                receipts.resolve(turn, name)
        source.authority.stop(turn)
        with pytest.raises(ConversationConflict):
            receipts.resolve(turn, name)
        assert len(handler.calls) == 2


def test_reject_tampered_proof_changed_host_and_multiple_cards(database, tmp_path, monkeypatch):
    with _card_gateway(tmp_path, monkeypatch) as (url, handler, _):
        source, turn, route = _fixture(database, tmp_path, "tampered-card", url, _card_spec())
        receipts = LoginReceipts(source)
        result = _open(route, turn)
        thread, admitted, evidence = source._receipt(turn, _NAME)
        altered: dict = dict(result, request=dict(result["request"], service_id="other_source"))
        for changes in ({"source": "mcp_gateway_read"}, {"invocation_request_sha256": "0"*64},
                        {"observation_sha256": "0"*64}, {"external_state_verified": True},
                        {"observation": altered, "observation_sha256": canonical_sha256(altered)}):
            with monkeypatch.context() as patch:
                patch.setattr(receipts, "_receipt", lambda *_: (thread, admitted, dict(evidence, **changes)))
                with pytest.raises(ValueError):
                    receipts.resolve(turn, _NAME)
        spec = _card_spec()
        config = source.gateway_factory()._config
        other = replace(spec, descriptor=replace(spec.descriptor, description="A different tool."))
        with monkeypatch.context() as patch:
            patch.setattr(source, "gateway_factory", lambda: McpGatewayToolAdapter(config, (other,)))
            with pytest.raises(ValueError):
                receipts.resolve(turn, _NAME)
        _open(route, turn, step=2)
        with pytest.raises(ValueError):
            receipts.resolve(turn, _NAME)
        assert len(handler.calls) == 2


def test_connection_card_contract_rejects_private_or_unbound_response_fields(tmp_path):
    result = dispatch_hub_tool(UniversalIntegrationHub(tmp_path), _NAME, _ARGS)
    card = dict(result["request"], request_id="1" * 32)
    _check_card(_ARGS, dict(result, request=card))
    for changes in ({"request_id": "bad"}, {"fill_attempts": 2}, {"auth_mode": "other"},
                    {"expires_epoch": 0}, {"service_kind": "email"}, {"default_url": "https://other.invalid"}):
        with pytest.raises(ValueError):
            _check_card(_ARGS, dict(result, request=dict(card, **changes)))
