"""End-to-end verification for Eva's official FastMCP (`MCPServer` / `ClientSession`) gateway (#76)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time

import httpx2
import pytest
import tiktoken

from eva.adapters.connectors.mcp_gateway import McpGatewayConfig, McpGatewayToolAdapter
from eva.application.orchestration import ToolRequest
from eva.bootstrap.contact_catalog import _ALWAYS_VISIBLE_APPLIANCE_TOOLS
from eva.operations.appliance_mcp_gateway import (
    BUILTIN_TOOL_DEFINITIONS,
    ApplianceMcpGatewayServer,
    UniversalIntegrationHub,
    build_appliance_gateway_catalog,
    dispatch_hub_tool,
)
from eva.providers.mcp_gateway import parse_mcp_gateway_catalog
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE


def test_fastmcp_entrypoint_and_plugin_line_budgets() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    entry = repo_root / "src" / "eva" / "operations" / "appliance_mcp_gateway.py"
    plugins_dir = repo_root / "src" / "eva" / "operations" / "mcp_plugins"
    entry_lines = sum(1 for _ in entry.open("rb"))
    assert entry_lines < 250, f"appliance_mcp_gateway.py must stay < 250 lines, got {entry_lines}"
    plugin_files = list(plugins_dir.glob("*.py"))
    assert len(plugin_files) >= 8
    for pf in plugin_files:
        cnt = sum(1 for _ in pf.open("rb"))
        assert cnt < 300, f"{pf.name} must stay < 300 lines, got {cnt}"


def test_tool_schema_token_budget_under_1800_tokens() -> None:
    enc = tiktoken.get_encoding("o200k_base")
    all_fn = [
        {"type": "function", "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}
        for t in BUILTIN_TOOL_DEFINITIONS
    ]
    all_tokens = len(enc.encode(json.dumps(all_fn, ensure_ascii=False)))
    assert all_tokens < 3600, f"Full MCP catalog exceeded compact ceiling: {all_tokens}"

    core_fn = [f for f in all_fn if f["name"] in _ALWAYS_VISIBLE_APPLIANCE_TOOLS]
    core_fn.append({
        "type": "function",
        "name": SMART_HOME_LIVE.name,
        "description": SMART_HOME_LIVE.description,
        "parameters": SMART_HOME_LIVE.input_schema,
    })
    turn1_tokens = len(enc.encode(json.dumps(core_fn, ensure_ascii=False)))
    assert turn1_tokens < 1800, f"Turn-1 eva2-local-core schema budget exceeded 1,800 tokens: {turn1_tokens}"


def _source(hub, sid, kind, url=None):
    hub.save_and_verify_service(service_id=sid, title=sid, service_kind=kind,
        base_url=url or f"imaps://{sid}.example.test", username="fake",
        secret="fixture-credential", auth_mode="imap_password", run_probe=False)


def test_personal_source_is_direct_and_never_touches_other_sources(tmp_path, monkeypatch):
    hub = UniversalIntegrationHub(tmp_path / "rt")
    _source(hub, "private_mail", "email")
    _source(hub, "work_calendar", "calendar", "https://calendar.example.test/caldav")
    calls = []

    def fixture_mail(sid, cfg, op, params):
        calls.append((sid, op, params))
        return {"ok": True, "recent_messages": [{"subject": "Inbox fixture"}]}

    def fixture_agenda(sid, cfg, op, params):
        calls.append((sid, op, params))
        return {"ok": True, "events": [{"summary": "First"}, {"summary": "Later"}]}

    monkeypatch.setattr(hub, "_exec_email", fixture_mail)
    monkeypatch.setattr(hub, "_exec_calendar", fixture_agenda)
    def read(kind, sid="", **extra):
        return dispatch_hub_tool(hub, "read_personal_source", {
            "kind": kind, "service_id": sid, "limit": 1, **extra,
        })
    mail = read("email")
    assert mail["service_id"] == "private_mail"
    assert mail["recent_messages"] == [{"subject": "Inbox fixture"}]
    assert calls == [("private_mail", "inbox_summary", {"limit": 1})]
    assert not hub.task_ledger_file.exists()

    def latest(sid, cfg, op, params):
        assert sid == "private_mail" and op == "read_latest"
        return {"ok": True, "folder": params["folder"], "body_text": "private fixture"}

    monkeypatch.setattr(hub, "_exec_email", latest)
    for folder, kind in (("sent", "latest_sent_email"), ("inbox", "latest_received_email")):
        result = read(kind)
        assert result["folder"] == folder and result["body_text"] == "private fixture"
        assert not hub.task_ledger_file.exists()
    monkeypatch.setattr(hub, "_exec_email", fixture_mail)
    assert read("calendar")["events"] == [{"summary": "First"}]
    assert calls[-1] == ("work_calendar", "upcoming", {"days": 14})
    _source(hub, "other_mail", "email")
    calls.clear()
    assert read("email") == {"ok": False, "status": "choose_source", "choices": [
        {"service_id": "other_mail", "title": "other_mail"},
        {"service_id": "private_mail", "title": "private_mail"},
    ]}
    assert read("latest_sent_email")["status"] == "choose_source"
    assert read("email", "work_calendar")["status"] == "source_not_configured"
    assert read("email", "personal_mail", operation="send_email")["status"] == "invalid_source_request"
    assert not calls
    assert read("email", "private_mail")["ok"]
    assert calls == [("private_mail", "inbox_summary", {"limit": 1})]

    def failing_connector(*_):
        raise OSError("private connection details")
    monkeypatch.setattr(hub, "_exec_email", failing_connector)
    assert read("email", "private_mail") == {"ok": False, "status": "source_unavailable"}


def test_official_mcp_streamable_http_client_list_and_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = UniversalIntegrationHub(tmp_path / "rt")
    token = "gw_fastmcp_test_secret_token_32chars_min"
    reg_token = "reg_fastmcp_test_secret_token_32chars_min"
    srv = ApplianceMcpGatewayServer(
        ("127.0.0.1", 0),
        hub=hub,
        gateway_token=token,
        registration_token=reg_token,
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        for _ in range(50):
            if getattr(srv._uvicorn, "started", False):
                break
            time.sleep(0.02)

        async def _check_unauth() -> int:
            async with httpx2.AsyncClient(trust_env=False) as hc:
                r = await hc.post(f"http://127.0.0.1:{port}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                return r.status_code

        assert asyncio.run(_check_unauth()) == 401

        specs = parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))
        adapter = McpGatewayToolAdapter(
            McpGatewayConfig(base_url=f"http://127.0.0.1:{port}", bearer_token=token, allow_plain_http=True),
            specs,
        )
        tools = asyncio.run(adapter.list_tools_mcp())
        expected = {item["name"]: item["annotations"] for item in BUILTIN_TOOL_DEFINITIONS}
        assert len(expected) == len(BUILTIN_TOOL_DEFINITIONS)
        assert set(asyncio.run(adapter.verify_catalog())) == set(expected)
        for rows in (tools, hub.discover_tools_catalog()["tools"]):
            assert {row["name"]: row["annotations"] for row in rows} == expected
        # A previous installation described this card differently. A mixed rollout
        # must fail verification before either worker is allowed to use the tools.
        from eva.adapters.connectors.mcp_gateway import mcp_gateway_catalog_binding
        from eva.contracts.canonical_json import canonical_sha256
        from eva.operations.mcp_plugins.catalog import gateway_tool_rows

        stale = build_appliance_gateway_catalog()
        card = next(row for row in gateway_tool_rows() if row["name"] == "toon_interactieve_kaart")
        card["annotations"]["idempotentHint"] = False
        digest = canonical_sha256(mcp_gateway_catalog_binding(card, contract=stale["contract"]))
        entry = next(tool for tool in stale["tools"] if tool["eva_name"] == card["name"])
        entry.update(execute_catalog_sha256=digest, observe_catalog_sha256=digest)
        old_adapter = McpGatewayToolAdapter(
            McpGatewayConfig(base_url=f"http://127.0.0.1:{port}", bearer_token=token, allow_plain_http=True),
            parse_mcp_gateway_catalog(json.dumps(stale)),
        )
        with pytest.raises(RuntimeError, match="differs from the sealed catalog"):
            asyncio.run(old_adapter.verify_catalog())
        assert set(asyncio.run(adapter.verify_catalog())) == set(expected)

        # A scan can revoke stale device consent. Never rescan during recovery.
        scans = []
        def overview(*, scan_lan):
            scans.append(scan_lan)
            return {"ok": True}
        monkeypatch.setattr(hub, "discover_overview", overview)
        name = "discover_network_and_vault"
        scan = next(spec for spec in specs if spec.execute_tool_name == name)
        request = ToolRequest(
            thread_id="scan-test", operation_id="scan-test", checkpoint_prefix="scan-test",
            tool_name=name, arguments={"scan_lan": True}, expected_proof={},
            observation_tool_name=name, observation_arguments={"scan_lan": True},
            tool_configuration_sha256=scan.configuration_sha256,
        )
        dispatch = asyncio.run(adapter.execute(request))
        assert scans == [True]
        assert asyncio.run(adapter.observe(request, dispatch)).evidence["observation"] == {"ok": True}
        assert asyncio.run(adapter.observe(request, None)).disposition == "pending"
        assert scans == [True]

        names = {row["name"] for row in tools}
        assert "discover_tools" in names
        assert "use_vault_service" in names
        assert "beheer_dagelijkse_automatiseringen" in names
        assert "beheer_eva_extensies" in names
        assert len(names) == 20

        async def listings():
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client

            url = f"http://127.0.0.1:{port}"
            async with httpx2.AsyncClient(trust_env=False, headers={"Authorization": f"Bearer {token}"}) as client:
                rest = (await client.get(url + "/tools")).json()["tools"]
                rpc = (await client.post(url + "/rpc", json={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/list"})).json()["result"]["tools"]
                async with streamable_http_client(url + "/mcp", http_client=client) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        advertised = (await session.list_tools()).tools
                        return rest, rpc, [t.model_dump(by_alias=True, exclude_none=True) for t in advertised]

        rest, rpc, sdk = asyncio.run(listings())
        _assert_annotations(rest, rpc, sdk)
        assert "read_personal_source" in names
        _source(hub, "private_mail", "email")
        monkeypatch.setattr(hub, "_exec_email", lambda sid, cfg, op, params: {
            "ok": (sid, op, params) == ("private_mail", "inbox_summary", {"limit": 1}), "recent_messages": [],
        })
        result = asyncio.run(adapter.call_tool_mcp("read_personal_source", {"kind": "email", "service_id": "", "limit": 1}))
        assert result["ok"] and result["service_id"] == "private_mail" and result["recent_messages"] == []

        disc = asyncio.run(adapter.call_tool_mcp("discover_tools", {"query": "wandscherm"}))
        assert disc["ok"] is True
        disc_tools = disc.get("tools")
        assert isinstance(disc_tools, list)
        assert any(isinstance(item, dict) and item.get("name") == "beheer_wandscherm" for item in disc_tools)

        saved = adapter._call_tool(
            "beheer_gezins_kennisbank",
            {
                "action": "opslaan",
                "titel": "Warmtepomp Filtercode",
                "inhoud_of_zoekterm": "Filtertype G4-280x280",
                "categorie": "code_of_serienummer",
            },
            "rpc_test_01",
        )
        assert saved["ok"] is True
        assert saved["status"] == "saved"
    finally:
        srv.server_close()
        t.join(timeout=2.0)


def _assert_annotations(rest, rpc, sdk) -> None:
    from eva.adapters.connectors.mcp_gateway import mcp_gateway_catalog_binding
    from eva.contracts.canonical_json import canonical_sha256

    reads = {"discover_tools", "read_personal_source", "lees_webpagina_diep"}
    local = {"discover_tools", "toon_interactieve_kaart", "maak_en_publiceer_creatie",
             "beheer_autonome_missies", "beheer_werkgeheugen_en_skills"}
    idempotent = reads | {"toon_interactieve_kaart", "maak_en_publiceer_creatie"}
    catalog = build_appliance_gateway_catalog()
    tools = {t["eva_name"]: t for t in catalog["tools"]}
    expected_hints = {t["name"]: t["annotations"] for t in BUILTIN_TOOL_DEFINITIONS}
    for rows in (rest, rpc, sdk):
        assert len(rows) == len(tools) == 20 and {r["name"] for r in rows} == set(tools)
        for row in rows:
            name = row["name"]
            hints = row["annotations"]
            assert hints == expected_hints[name]
            assert all(type(value) is bool for value in hints.values())
            assert hints["readOnlyHint"] == (tools[name]["operation_kind"] == "read")
            assert hints == {"readOnlyHint": name in reads, "destructiveHint": name not in reads,
                             "idempotentHint": name in idempotent, "openWorldHint": name not in local}
    for row in rest:
        tool = tools[row["name"]]
        digest = tool["execute_catalog_sha256"]
        assert digest == tool["observe_catalog_sha256"]
        for key, value in row["annotations"].items():
            changed = {**row, "annotations": {**row["annotations"], key: not value}}
            assert canonical_sha256(mcp_gateway_catalog_binding(
                changed, contract=catalog["contract"])) != digest


def test_all_published_names_route_to_the_declared_handler(monkeypatch):
    """Use real dispatch with inert method boundaries. Never invoke a connector."""
    from unittest.mock import create_autospec
    from eva.operations import appliance_mcp_gateway as gateway

    handlers = {
        "discover_tools": "discover_tools_catalog",
        "discover_network_and_vault": "discover_overview",
        "request_owner_connection": "record_connection_request",
        "read_personal_source": "read_personal_source",
        "use_vault_service": "execute_service",
        "build_and_run_capability": "handle_capability_tool",
        "beheer_gezins_kennisbank": "handle_knowledge_bank_tool",
        "toon_interactieve_kaart": "handle_spatial_card_tool",
        "beheer_gezinsbord": "handle_family_board_tool",
        "lees_webpagina_diep": "handle_deep_web_read_tool",
        "bestuur_echte_browser": "handle_browser_tool",
        "maak_en_publiceer_creatie": "handle_creation_tool",
        "beheer_autonome_missies": "handle_missions_tool",
        "beheer_dagelijkse_automatiseringen": "handle_scheduled_automations_tool",
        "aide2_zelfontwikkeling_en_herstel": "handle_aide2_tool",
        "voer_systeem_en_engineering_uit": "handle_engineering_tool",
        "beheer_github_issues": "handle_github_issues_tool",
        "beheer_wandscherm": "handle_wall_dashboard_tool",
        "beheer_eva_extensies": "handle_eva_extensions_tool",
        "beheer_werkgeheugen_en_skills": "handle_hermes_memory_and_skills_tool",
    }
    assert set(handlers) == {s["name"] for s in BUILTIN_TOOL_DEFINITIONS}
    hub = create_autospec(UniversalIntegrationHub, instance=True)
    hub.begin_task_step.return_value = ("", "")
    for spec in BUILTIN_TOOL_DEFINITIONS:
        assert spec["handler"].__name__ == spec["name"]
        assert gateway._HANDLERS[spec["name"]] is spec["handler"]
    assert dispatch_hub_tool(hub, "read_personal_source", {})["status"] == "invalid_source_request"
    personal = create_autospec(gateway._HANDLERS["read_personal_source"])
    monkeypatch.setitem(gateway._HANDLERS, "read_personal_source", personal)
    for name, handler in handlers.items():
        hook = personal if handler == "read_personal_source" else getattr(hub, handler)
        hook.return_value = {"handler": handler}
        assert dispatch_hub_tool(hub, name, {}) == {"handler": handler}
        hook.assert_called_once()
        if name in {"build_and_run_capability", "aide2_zelfontwikkeling_en_herstel"}:
            hook.assert_called_once_with({}, autonomous=True)
    assert dispatch_hub_tool(hub, "execute_service", {})["ok"] is False
    assert dispatch_hub_tool(hub, "use_vault_service", {"operation": "send_email"})["status"] == "approval_required"


def test_research_and_lookup_metadata_does_not_publish_internal_tools():
    from eva.adapters.model.research_tools import OwnerResearchContinuationTool
    from eva.bootstrap.public_lookup import PublicLookupTool

    for internal in (OwnerResearchContinuationTool, PublicLookupTool):
        assert internal.annotations == {
            "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True,
        }
        assert all(internal.tool_name != item["name"] for item in BUILTIN_TOOL_DEFINITIONS)


def test_historical_mcp_decorators_explicitly_classify_every_tool():
    import ast
    folder = Path(__file__).resolve().parents[2] / "archive/history/eva2/experiments/pydantic-mcp-discovery-v1"
    found = set()
    for path in (folder / "candidate.py", folder / "mcp_fixture_server.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                        and decorator.func.attr == "tool"):
                    continue
                value = next(kw.value for kw in decorator.keywords if kw.arg == "annotations")
                if isinstance(value, ast.Call):
                    assert ast.unparse(value.func) == "ToolAnnotations.model_validate"
                    value, = value.args
                hints = ast.literal_eval(value)
                assert set(hints) == {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
                assert all(type(v) is bool for v in hints.values())
                found.add(node.name)
    assert len(found) == 6


def test_upstream_catalog_requires_trusted_certificate_and_matching_hostname(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import ssl
    import subprocess

    cert = tmp_path / "test-ca.pem"
    key = tmp_path / "test-key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    received = []

    class Catalog(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, message["method"], self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                                         "result": {"tools": [{"name": "lookup"}]}}).encode())

    hub = UniversalIntegrationHub(tmp_path / "test-runtime")
    with HTTPServer(("127.0.0.1", 0), Catalog) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            def register(host):
                return hub.register_gateway({"name": host, "url": f"https://{host}:{server.server_port}/mcp",
                                             "auth_type": "bearer", "auth_token": "fixture-value"})["id"]

            local = register("localhost")
            with pytest.raises(ssl.SSLCertVerificationError):
                hub.discover_upstream_tools(local)
            monkeypatch.setenv("SSL_CERT_FILE", str(cert))
            with pytest.raises(ssl.SSLCertVerificationError):
                hub.discover_upstream_tools(register("127.0.0.1"))
            assert not received
            assert [row["name"] for row in hub.discover_upstream_tools(local)] == ["lookup"]
            assert received == [("/mcp", "tools/list", "Bearer fixture-value")]
        finally:
            server.shutdown()
            worker.join(timeout=3)


def test_rejected_catalog_certificate_returns_only_controlled_error(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import ssl

    hub = UniversalIntegrationHub(tmp_path / "test-runtime")

    def reject(_gateway_id):
        raise ssl.SSLCertVerificationError("private-certificate-detail")

    monkeypatch.setattr(hub, "discover_upstream_tools", reject)
    registration = "test-registration-only-" + "x" * 24
    gateway = ApplianceMcpGatewayServer(("127.0.0.1", 0), hub=hub,
                                        gateway_token="g" * 40, registration_token=registration)
    try:
        async def app(scope, receive, send):
            await gateway._asgi_app(scope, receive, send)

        client = TestClient(app, raise_server_exceptions=False)
        response = client.get("/tools?gateway_id=test", headers={"Authorization": f"Bearer {registration}"})
        assert response.status_code == 502
        assert response.json() == {"error": "upstream_certificate_invalid"}
    finally:
        gateway.server_close()


def test_wall_starts_without_core_http_routes_or_mcp_server(tmp_path):
    """Use a fresh interpreter. Other tests may already have started the gateway."""
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[3] / "src"
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from eva.bootstrap.appliance_wizard_cli import create_appliance_wizard_app
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
from unittest.mock import Mock
assert callable(UniversalIntegrationHub)
assert create_appliance_wizard_app(Mock(runtime_root=".")).routes
assert "mcp.server.mcpserver" not in sys.modules
assert "eva.adapters.api.app" not in sys.modules
from eva.adapters.api import MemoryRecallRuntime, RuntimeHealth, create_app, app
assert MemoryRecallRuntime is app.MemoryRecallRuntime
assert RuntimeHealth is app.RuntimeHealth
assert create_app is app.create_app
"""
    subprocess.run([sys.executable, "-B", "-c", code, str(src)], cwd=tmp_path, check=True, timeout=60)
