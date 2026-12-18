"""Official `mcp` SDK (`MCPServer` / StreamableHTTP) entrypoint for Eva's local MCP Gateway (#76)."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import socket
import time
from typing import Any, Mapping
from urllib.parse import parse_qs

from mcp.server.mcpserver import MCPServer
import uvicorn
from eva.adapters.connectors.mcp_gateway import register_inprocess_gateway_dispatcher, unregister_inprocess_gateway_dispatcher
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.atelier_and_missions import validate_capability_python_ast
from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS, build_appliance_gateway_catalog, gateway_tool_rows
from eva.operations.mcp_plugins.common import canonical_safe_value, detect_local_unifi_console, ensure_gateway_runtime_files
from eva.operations.mcp_plugins.personal_source_read import read_personal_source


def dispatch_hub_tool(hub: UniversalIntegrationHub, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if tool_name == "read_personal_source": return canonical_safe_value(read_personal_source(hub, arguments))
    if tool_name == "use_vault_service" and str(arguments.get("operation", "")).strip().lower() == "send_email":
        return {"ok": False, "status": "approval_required", "message_nl": "Maak een concept met prepare_eva_email en bevestig het in de eigenaar-cockpit."}
    step_id, auto_tid = "", ""
    try:
        step_id, auto_tid = hub.begin_task_step(tool_name=tool_name, arguments=arguments)
    except Exception:
        pass
    t0 = time.monotonic()
    out = canonical_safe_value(_invoke_raw(hub, tool_name, arguments))
    elapsed_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
    try:
        res_map = out if isinstance(out, Mapping) else {"ok": True}
        if step_id:
            hub.complete_task_step(step_id, auto_task_id=auto_tid, tool_name=tool_name, arguments=arguments, result=res_map, elapsed_ms=elapsed_ms)
        else:
            hub.append_task_step(tool_name=tool_name, arguments=arguments, result=res_map, elapsed_ms=elapsed_ms)
    except Exception:
        pass
    raw_txt = json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(raw_txt.encode("utf-8")) > 60_000:
        return {"ok": bool(out.get("ok", True)) if isinstance(out, dict) else True, "truncated": True, "preview": raw_txt[:48_000]}
    return out if isinstance(out, dict) else {"ok": True, "result": out}


def _invoke_raw(hub: UniversalIntegrationHub, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    if tool_name == "discover_tools":
        return hub.discover_tools_catalog(str(args.get("query") or ""))
    if tool_name == "discover_network_and_vault":
        return hub.discover_overview(scan_lan=bool(args.get("scan_lan", False)))
    if tool_name == "request_owner_connection":
        return hub.record_connection_request(args)
    if tool_name == "use_vault_service":
        try:
            extra = json.loads(str(args.get("params_json") or "{}") or "{}")
            extra = extra if isinstance(extra, dict) else {}
        except ValueError:
            extra = {}
        return hub.execute_service(str(args.get("service_id") or ""), str(args.get("operation") or "summary"), extra)
    routes = {
        "build_and_run_capability": lambda item: hub.handle_capability_tool(item, autonomous=True),
        "beheer_gezins_kennisbank": hub.handle_knowledge_bank_tool,
        "toon_interactieve_kaart": hub.handle_spatial_card_tool,
        "beheer_gezinsbord": hub.handle_family_board_tool,
        "lees_webpagina_diep": hub.handle_deep_web_read_tool,
        "bestuur_echte_browser": hub.handle_browser_tool,
        "maak_en_publiceer_creatie": hub.handle_creation_tool,
        "beheer_autonome_missies": hub.handle_missions_tool,
        "beheer_dagelijkse_automatiseringen": hub.handle_scheduled_automations_tool,
        "aide2_zelfontwikkeling_en_herstel": lambda item: hub.handle_aide2_tool(item, autonomous=True),
        "voer_systeem_en_engineering_uit": hub.handle_engineering_tool,
        "beheer_github_issues": hub.handle_github_issues_tool,
        "beheer_wandscherm": hub.handle_wall_dashboard_tool,
        "beheer_eva_extensies": hub.handle_eva_extensions_tool,
        "beheer_werkgeheugen_en_skills": hub.handle_hermes_memory_and_skills_tool,
    }
    fn = routes.get(tool_name); return fn(args) if fn is not None else {"ok": False, "message_nl": f"Onbekende gateway-tool: {tool_name}"}


def create_fastmcp_server(hub: UniversalIntegrationHub) -> MCPServer:
    mcp = MCPServer("eva-appliance-gateway")
    py_types = {"string": str, "boolean": bool, "integer": int}
    for spec in BUILTIN_TOOL_DEFINITIONS:
        name = spec["name"]
        params = [
            inspect.Parameter(k, inspect.Parameter.KEYWORD_ONLY, default=(False if v.get("type") == "boolean" else (0 if v.get("type") == "integer" else "")), annotation=py_types.get(v.get("type", "string"), Any))
            for k, v in spec["input_schema"]["properties"].items()
        ]
        fn = _make_tool_fn(hub, name)
        fn.__name__ = name
        fn.__annotations__ = {**{p.name: p.annotation for p in params}, "return": dict[str, Any]}
        fn.__signature__ = inspect.Signature(parameters=params, return_annotation=dict[str, Any])  # type: ignore[attr-defined]
        mcp.add_tool(fn, name=name, description=spec["description"], structured_output=False)
    return mcp


def _make_tool_fn(hub: UniversalIntegrationHub, name: str) -> Any:
    async def _handler(**kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(dispatch_hub_tool, hub, name, dict(kwargs))

    return _handler


async def _send_json(send: Any, status: int, payload: Any) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json; charset=utf-8"), (b"content-length", str(len(raw)).encode("ascii")), (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": raw})


async def _read_json(receive: Any) -> dict[str, Any]:
    chunks = bytearray()
    while True:
        msg = await receive()
        chunks.extend(msg.get("body", b""))
        if len(chunks) > 524_288 or not msg.get("more_body", False):
            break
    val = json.loads(chunks.decode("utf-8")) if chunks else {}
    return val if isinstance(val, dict) else {}


class ApplianceMcpGatewayServer:
    """Authenticated StreamableHTTP (`/mcp`) + ContextForge (`/tools`, `/gateways`, `/rpc`) ASGI server."""

    def __init__(self, address: tuple[str, int], *, hub: UniversalIntegrationHub, gateway_token: str, registration_token: str) -> None:
        self.hub = hub
        self.gateway_token = gateway_token
        self.registration_token = registration_token
        self.mcp = create_fastmcp_server(hub)
        self._mcp_app = self.mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True, host=address[0] or "127.0.0.1")
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(address)
        self._sock.listen(64)
        self.server_address = self._sock.getsockname()

        async def _entry(scope: dict[str, Any], receive: Any, send: Any) -> None:
            await self._asgi_app(scope, receive, send)

        self._uvicorn = uvicorn.Server(uvicorn.Config(_entry, interface="asgi3", log_level="error", lifespan="on"))

    def _check_bearer(self, headers: dict[bytes, bytes], *, allow_registration: bool = False) -> bool:
        hdr = headers.get(b"authorization", b"").decode("latin1").strip()
        if not hdr.startswith("Bearer "):
            return False
        cand = hdr[7:].strip()
        return hmac.compare_digest(cand, self.gateway_token) or (allow_registration and hmac.compare_digest(cand, self.registration_token))

    async def _asgi_app(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self._mcp_app(scope, receive, send)
            return
        path, method = scope.get("path", ""), scope.get("method", "GET")
        if path == "/health" and method == "GET":
            await _send_json(send, 200, {"status": "healthy", "transport": "mcp_streamable_http"})
            return
        hdrs = {k.lower(): v for k, v in scope.get("headers", [])}
        if path.startswith("/mcp"):
            if not self._check_bearer(hdrs, allow_registration=False):
                await _send_json(send, 401, {"error": "unauthorized"})
                return
            await self._mcp_app(scope, receive, send)
            return
        if path == "/tools" and method == "GET":
            if not self._check_bearer(hdrs, allow_registration=True):
                await _send_json(send, 401, {"error": "unauthorized"})
                return
            gw_id = (parse_qs(scope.get("query_string", b"").decode("latin1")).get("gateway_id") or [""])[0]
            rows = (
                await asyncio.to_thread(self.hub.discover_upstream_tools, gw_id)
                if gw_id
                else gateway_tool_rows()
            )
            await _send_json(send, 200, {"tools": rows, "nextCursor": None})
            return
        if path == "/gateways":
            if not self._check_bearer(hdrs, allow_registration=True):
                await _send_json(send, 401, {"error": "unauthorized"})
                return
            if method == "GET":
                await _send_json(send, 200, {"gateways": await asyncio.to_thread(self.hub.list_registered_gateways)})
                return
            if method == "POST":
                try:
                    req_body = await _read_json(receive)
                    await _send_json(send, 200, await asyncio.to_thread(self.hub.register_gateway, req_body))
                except Exception as exc:
                    await _send_json(send, 400, {"error": str(exc)[:180]})
                return
        if path == "/rpc" and method == "POST":
            if not self._check_bearer(hdrs, allow_registration=False):
                await _send_json(send, 401, {"error": "unauthorized"})
                return
            req = await _read_json(receive)
            rpc_id, m = req.get("id"), req.get("method")
            raw_p = req.get("params")
            params: dict[str, Any] = dict(raw_p) if isinstance(raw_p, dict) else {}
            if m == "tools/list":
                await _send_json(send, 200, {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": gateway_tool_rows()}})
                return
            if m == "tools/call":
                raw_a = params.get("arguments")
                call_args: dict[str, Any] = dict(raw_a) if isinstance(raw_a, dict) else {}
                out = await asyncio.to_thread(dispatch_hub_tool, self.hub, str(params.get("name") or ""), call_args)
                txt = json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                await _send_json(send, 200, {"jsonrpc": "2.0", "id": rpc_id, "result": {"isError": False, "content": [{"type": "text", "text": txt}]}})
                return
            await _send_json(send, 200, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": "Method not found"}})
            return
        await _send_json(send, 404, {"error": "not_found"})

    def _close_sock(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def serve_forever(self) -> None:
        try:
            self._uvicorn.run(sockets=[self._sock])
        finally:
            self._close_sock()

    async def serve_async(self) -> None:
        setattr(self._uvicorn, "install_signal_handlers", lambda: None)
        h, p = (self.server_address[0], int(self.server_address[1])) if isinstance(self.server_address, tuple) else ("127.0.0.1", 44712)
        base_url = f"http://{h}:{p}"
        register_inprocess_gateway_dispatcher(base_url, self.gateway_token, lambda n, a: dispatch_hub_tool(self.hub, n, a))
        try:
            await self._uvicorn.serve(sockets=[self._sock])
        finally:
            unregister_inprocess_gateway_dispatcher(base_url)
            self._close_sock()

    def shutdown(self) -> None:
        self._uvicorn.should_exit = True

    def server_close(self) -> None:
        self._uvicorn.should_exit = True
        if not getattr(self._uvicorn, "started", False):
            self._close_sock()

__all__ = ["ApplianceMcpGatewayServer", "BUILTIN_TOOL_DEFINITIONS", "UniversalIntegrationHub", "build_appliance_gateway_catalog", "create_fastmcp_server", "detect_local_unifi_console", "dispatch_hub_tool", "ensure_gateway_runtime_files", "gateway_tool_rows", "validate_capability_python_ast"]
