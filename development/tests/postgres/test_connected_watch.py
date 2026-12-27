"""From a sealed public connector receipt to a fresh read, never a repeated invocation."""

import json
from contextlib import AbstractContextManager, contextmanager
from typing import cast
from unittest.mock import Mock

import pytest
from tests.connectors.test_mcp_gateway import _gateway
from tests.operations.test_vault_public import GRANT, ID, SPEC
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414
from tests.postgres.test_work_watch_source import _fixture

from eva.application.conversation import ConversationActionCall, ConversationConflict
from eva.application.skill_sources import _specs
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub, dispatch_hub_tool, gateway_tool_rows
from eva.operations.mcp_plugins import vault_public as public
from eva.operations.mcp_plugins.common import write_private_json
from eva.operations.mcp_plugins.public_watch import PublicWatchReader

_TOOL = "use_vault_service"
_POINTER = "/data/price"


@contextmanager
def public_gateway(root, monkeypatch, readings):
    """Serve the real public connector on loopback. Only the JSON feed is synthetic."""
    spec = next(s for s in _specs().values() if s.descriptor.name == _TOOL)

    def read(host, path, query, expected):
        if f"https://{host}{path}" != SPEC["url"] or query != SPEC["query"]:
            raise ValueError("Unknown fixture feed")
        return {key: readings[key] for key in expected if key in readings}

    def post(self):
        if self.path != "/rpc":
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append(body)
        params = body["params"]
        args = params["arguments"]
        if (body["method"] != "tools/call" or params["name"] != _TOOL
                or args["operation"] not in {"list_public", "connect_public", "request", "repair_public"}
                or (args["operation"] != "list_public" and not args["service_id"].startswith("public_"))):
            self.send_error(403)
            return
        result = dispatch_hub_tool(hub, _TOOL, args)
        self._json({"jsonrpc": "2.0", "id": body["id"], "result": {
            "isError": False, "content": [{"type": "text", "text": json.dumps(result)}]}})

    with monkeypatch.context() as patch:
        patch.setattr(public, "_read", Mock(side_effect=read))
        hub = UniversalIntegrationHub(root)
        patch.setattr(hub, "public_authorize", Mock(), raising=False)
        write_private_json(root / "private/mcp-owner-mandate.json", GRANT)
        with cast(AbstractContextManager, _gateway()) as (url, handler):
            patch.setattr(handler, "catalog", [row for row in gateway_tool_rows() if row["name"] == _TOOL])
            patch.setattr(handler, "do_POST", post)
            yield url, handler, spec, hub


def _invoke(route, turn, step, operation, params):
    args = {"service_id": ID, "operation": operation, "params_json": json.dumps(params)}
    call = ConversationActionCall(f"public-{step}", _TOOL, args)
    receipt = route.execute(turn, call, step_index=step)
    assert receipt.output["status"] == "verified"
    result = receipt.output["result"]
    assert isinstance(result, dict)
    return result


def _source(database, tmp_path, name, url, spec, hub):
    source, turn, route = _fixture(database, tmp_path, name, url, spec)
    source.public = PublicWatchReader(hub.services_file, tmp_path / "authority.json")
    return source, turn, route


def test_discovery_then_connection_allows_fresh_reads_without_replaying_connect(database, tmp_path, monkeypatch):
    readings: dict = {"price": 10}
    with public_gateway(tmp_path, monkeypatch, readings) as (url, handler, spec, hub):
        source, turn, route = _source(database, tmp_path, "connected-watch", url, spec, hub)
        assert _invoke(route, turn, 0, "list_public", {})["services"] == []
        with pytest.raises(ValueError):
            source.pin(turn, _TOOL, _POINTER)
        assert _invoke(route, turn, 1, "connect_public", SPEC)["data"] == readings
        previous = hub.services_file.read_bytes()
        pin = source.pin(turn, _TOOL, _POINTER)
        assert pin["sha256"] == canonical_sha256(10)
        assert SPEC["url"] not in json.dumps(pin)
        assert pin["request"]["operation"] == "request"
        assert json.loads(pin["request"]["params_json"]) == {"query": SPEC["query"]}
        assert cast(Mock, public._read).call_count == 1
        assert source.observe(turn, pin) == pin["sha256"]
        readings["price"] = 0
        assert source.observe(turn, pin) == canonical_sha256(0)
        readings["price"] = "0"
        with pytest.raises(ValueError):
            source.observe(turn, pin)
        assert cast(Mock, public._read).call_count == 4
        assert hub.services_file.read_bytes() == previous
        assert [c["params"]["arguments"]["operation"] for c in handler.calls] == ["list_public", "connect_public"]


def test_pin_changes_pending_credentials_and_revocation_stop_before_network(database, tmp_path, monkeypatch):
    with public_gateway(tmp_path, monkeypatch, {"price": 10}) as (url, handler, spec, hub):
        source, turn, route = _source(database, tmp_path, "connected-denied", url, spec, hub)
        _invoke(route, turn, 0, "connect_public", SPEC)
        pin = source.pin(turn, _TOOL, _POINTER)
        for changes in ({"operation": "connect_public"}, {"service_id": "public_other"},
                        {"params_json": '{"query":{"symbol":"USD"}}'}):
            with pytest.raises(ValueError):
                source.observe(turn, dict(pin, request=dict(pin["request"], **changes)))
        write_private_json(hub.pending_file, {"service_id": ID})
        with pytest.raises(ValueError):
            source.observe(turn, pin)
        hub.pending_file.unlink()
        source.authority.stop(turn)
        with pytest.raises(ConversationConflict):
            source.observe(turn, pin)
        assert cast(Mock, public._read).call_count == len(handler.calls) == 1


def test_failed_attempt_then_recheck_selects_one_source_even_after_later_calls(database, tmp_path, monkeypatch):
    with public_gateway(tmp_path, monkeypatch, {"price": 12}) as (url, handler, spec, hub):
        source, turn, route = _source(database, tmp_path, "connected-ambiguous", url, spec, hub)
        assert _invoke(route, turn, 0, "connect_public", dict(SPEC, expect_keys=["absent"]))["ok"] is False
        with pytest.raises(ValueError):
            source.pin(turn, _TOOL, _POINTER)
        _invoke(route, turn, 1, "connect_public", SPEC)
        pin = source.pin(turn, _TOOL, _POINTER)
        _invoke(route, turn, 2, "request", {"query": SPEC["query"]})
        newer = source.pin(turn, _TOOL, _POINTER)
        assert newer["origin"] != pin["origin"] and newer["sha256"] == pin["sha256"]
        args: dict = {"service_id": "public_other", "operation": "connect_public", "params_json": json.dumps(SPEC)}
        route.execute(turn, ConversationActionCall("other", _TOOL, args), step_index=3)
        with pytest.raises(ValueError):
            source.pin(turn, _TOOL, _POINTER)
        assert source.observe(turn, pin) == pin["sha256"]
        assert len(handler.calls) == 4


def test_public_watch_recovers_without_reconnect_and_admits_one_job(database, tmp_path, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from tests.postgres.test_recurring_private_work import _runs, _start, _succeed, _view
    from tests.postgres.test_scheduled_tool_nullability import configured
    from eva.adapters.connectors.mcp_gateway import McpGatewayConfig, McpGatewayToolAdapter
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
    from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
    from eva.application.orchestration import AsyncToolPort
    from eva.bootstrap.work_watch import configured_watch_source
    from eva.contracts.timestamps import format_required_utc_timestamp as utc
    from eva.providers.mcp_owner_authority import McpOwnerAuthority
    from eva.providers.procedure_reference_actions import ProcedureReferenceActions

    readings = {"price": 37}
    service, turn, clock = configured(database, "public-restart")
    step = timedelta(minutes=5)
    with public_gateway(tmp_path, monkeypatch, readings) as (url, handler, spec, hub):
        path = tmp_path / "private/mcp-owner-mandate.json"
        write_private_json(path, {**GRANT, "mandate_id": "test", "tenant_id": turn.tenant_id,
            "installation_id": turn.installation_id, "owner_principal_id": turn.principal_id,
            "issued_at": "2020-01-01T00:00:00Z", "authorization_source": "test", "local_networks": []})

        def factory():
            return McpGatewayToolAdapter(McpGatewayConfig(url, "fixture", allow_plain_http=True), (spec,))

        def restart():
            authority = McpOwnerAuthority(database, str(path))
            route = ProcedureReferenceActions(database, authority=authority, gateway_factory=factory,
                                              authorize_turn=authority.authorize_turn)
            service.watch_source = configured_watch_source(database, SimpleNamespace(external_tools=(route,)))
            return ScheduledOwnerWork(service)

        scheduler = restart()
        gateway = factory()
        route = PostgresExternalConversationTools(database, gateway.planner(allow_unverified=True),
                                                  cast(AsyncToolPort, gateway))
        assert _invoke(route, turn, 0, "connect_public", SPEC)["ok"]
        scheduler.schedule(turn, request_key="one", request={
            "task": "Check the selected field", "run_at": utc(clock[0] + step), "repeat_minutes": 5,
            "watch": {"action_name": _TOOL, "pointer": _POINTER}})
        clock[0] += step
        assert scheduler.run_once() == "unchanged"
        readings.clear()
        clock[0] += step
        assert scheduler.run_once() == "watch_unavailable" and not _runs(service)
        scheduler = restart()
        readings["price"] = 48
        clock[0] += step
        assert scheduler.run_once() == "dispatched"
        active = _start(service, clock, _view(service)["work_id"])
        assert ID in active.spec.task and "request" in active.spec.task and "EUR" in active.spec.task
        assert "connect_public" not in active.spec.task and SPEC["url"] not in active.spec.task
        _succeed(service, active, clock, "Updated")
        clock[0] += step
        assert scheduler.run_once() == "unchanged" and len(_runs(service)) == 1
        assert len(handler.calls) == 1
