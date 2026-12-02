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
from eva.bootstrap.contact_catalog import _ALWAYS_VISIBLE_APPLIANCE_TOOLS
from eva.operations.appliance_mcp_gateway import (
    BUILTIN_TOOL_DEFINITIONS,
    ApplianceMcpGatewayServer,
    UniversalIntegrationHub,
    build_appliance_gateway_catalog,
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
    assert all_tokens < 3600, f"Full 17-tool MCP catalog exceeded compact ceiling: {all_tokens}"

    core_fn = [f for f in all_fn if f["name"] in _ALWAYS_VISIBLE_APPLIANCE_TOOLS]
    core_fn.append({
        "type": "function",
        "name": SMART_HOME_LIVE.name,
        "description": SMART_HOME_LIVE.description,
        "parameters": SMART_HOME_LIVE.input_schema,
    })
    turn1_tokens = len(enc.encode(json.dumps(core_fn, ensure_ascii=False)))
    assert turn1_tokens < 1800, f"Turn-1 eva2-local-core schema budget exceeded 1,800 tokens: {turn1_tokens}"


def test_official_mcp_streamable_http_client_list_and_call(tmp_path: Path) -> None:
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
            async with httpx2.AsyncClient() as hc:
                r = await hc.post(f"http://127.0.0.1:{port}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                return r.status_code

        assert asyncio.run(_check_unauth()) == 401

        specs = parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))
        adapter = McpGatewayToolAdapter(
            McpGatewayConfig(base_url=f"http://127.0.0.1:{port}", bearer_token=token, allow_plain_http=True),
            specs,
        )
        tools = asyncio.run(adapter.list_tools_mcp())
        names = {row["name"] for row in tools}
        assert "discover_tools" in names
        assert "use_vault_service" in names
        assert "beheer_dagelijkse_automatiseringen" in names
        assert len(names) == 18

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
