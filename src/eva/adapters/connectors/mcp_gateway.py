"""Generic, proof-first tool execution through an authenticated MCP gateway."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
import hmac
import json
import threading
from typing import Any
from urllib import error, parse, request as urllib_request

from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
    ConversationToolDescriptor,
    ConversationToolPreparation,
    ConversationTurn,
)
from eva.application.task_runtime import engine
from eva.application.schema_validation import validate_schema_value
from eva.application.orchestration import (
    ToolDispatchResult,
    ToolExecutionRejected,
    ToolProofObservation,
    ToolRequest,
)
from eva.contracts.base import JsonValue, validate_json_value
from eva.contracts.canonical_json import canonical_sha256


class McpGatewayToolUnreachable(RuntimeError):
    """Catalog admission is refused until the gateway reports actual reachability."""


class McpGatewayUnavailable(RuntimeError):
    """Gateway transport failed; private exception context is never its message."""

    def __init__(self) -> None:
        super().__init__("MCP gateway request failed")


_ORCHESTRATOR_TIMEOUT_MARGIN_SECONDS = 5

InprocessGatewayDispatcher = Callable[[str, dict[str, Any]], dict[str, Any]]
_INPROCESS_GATEWAYS_LOCK = threading.Lock()
_INPROCESS_GATEWAYS: dict[str, tuple[str, InprocessGatewayDispatcher]] = {}


def _normalize_gateway_key(base_url: str) -> str:
    parsed = parse.urlsplit((base_url or "").strip().rstrip("/"))
    host = (parsed.hostname or "").lower()
    if host == "localhost":
        host = "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme.lower()}://{host}:{port}"


def register_inprocess_gateway_dispatcher(
    base_url: str,
    bearer_token: str,
    dispatcher: InprocessGatewayDispatcher,
) -> None:
    """Register an embedded in-process gateway so same-process Core calls avoid TCP/HTTP loopback."""
    if not base_url or not bearer_token:
        return
    with _INPROCESS_GATEWAYS_LOCK:
        _INPROCESS_GATEWAYS[_normalize_gateway_key(base_url)] = (bearer_token, dispatcher)


def unregister_inprocess_gateway_dispatcher(base_url: str) -> None:
    if not base_url:
        return
    with _INPROCESS_GATEWAYS_LOCK:
        _INPROCESS_GATEWAYS.pop(_normalize_gateway_key(base_url), None)


def _lookup_inprocess_gateway_dispatcher(
    base_url: str,
    bearer_token: str,
) -> InprocessGatewayDispatcher | None:
    with _INPROCESS_GATEWAYS_LOCK:
        entry = _INPROCESS_GATEWAYS.get(_normalize_gateway_key(base_url))
    if entry is None:
        return None
    expected_token, dispatcher = entry
    if not hmac.compare_digest(expected_token, bearer_token or ""):
        return None
    return dispatcher


@dataclass(frozen=True, slots=True)
class McpGatewayConfig:
    base_url: str
    bearer_token: str = field(repr=False)
    request_timeout_seconds: int = 15
    allow_plain_http: bool = False
    session_id: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        engine().mcp_config(self)


@dataclass(frozen=True, slots=True)
class McpGatewayProofBinding:
    argument_name: str
    observed_name: str

    def __post_init__(self) -> None:
        engine().mcp_binding(self.argument_name, self.observed_name, True)


@dataclass(frozen=True, slots=True)
class McpGatewayArgumentBinding:
    """Map one Eva-facing argument to one provider-facing argument."""

    argument_name: str
    provider_name: str

    def __post_init__(self) -> None:
        engine().mcp_binding(self.argument_name, self.provider_name, False)


@dataclass(frozen=True, slots=True)
class McpGatewayToolSpec:
    """Sealed tool with explicit read, effect-readback or invocation semantics."""

    descriptor: ConversationToolDescriptor
    execute_tool_name: str
    observe_tool_name: str
    execute_catalog_name: str
    observe_catalog_name: str
    execute_catalog_sha256: str
    observe_catalog_sha256: str
    proof_bindings: tuple[McpGatewayProofBinding, ...]
    contract: str = "EvaMcpGatewayProvider/v1"
    execute_argument_bindings: tuple[McpGatewayArgumentBinding, ...] = ()
    observe_argument_bindings: tuple[McpGatewayArgumentBinding, ...] = ()
    operation_kind: str | None = None

    def __post_init__(self) -> None:
        engine().mcp_spec(self, McpGatewayArgumentBinding)

    @property
    def configuration_sha256(self) -> str:
        return engine().mcp_configuration(self)


class McpGatewayToolPlanner:
    """Validate a model call and bind its expected proof without provider logic."""

    def __init__(
        self,
        specs: tuple[McpGatewayToolSpec, ...],
        provider_input_schemas: (
            dict[tuple[str, str], dict[str, JsonValue]] | None
        ) = None,
        *,
        execution_timeout_seconds: int = 10,
        verification_timeout_seconds: int = 10,
        verify_on_demand: (
            Callable[[], Awaitable[dict[tuple[str, str], dict[str, JsonValue]]]] | None
        ) = None,
    ) -> None:
        if (
            not specs
            or len({item.descriptor.name for item in specs}) != len(specs)
            or not 1 <= execution_timeout_seconds <= 60
            or not 1 <= verification_timeout_seconds <= 60
        ):
            raise ValueError("MCP gateway action catalog is invalid")
        if provider_input_schemas is None:
            if any(item.contract != "EvaMcpGatewayProvider/v1" for item in specs):
                raise ValueError("MCP gateway v2/v3/v4 planner requires verified schemas")
            provider_input_schemas = {
                (tool_name, phase): item.descriptor.input_schema
                for item in specs
                for tool_name, phase in (
                    (item.execute_tool_name, "execute"),
                    (item.observe_tool_name, "observe"),
                )
            }
        self._specs = {item.descriptor.name: item for item in specs}
        self._provider_input_schemas = provider_input_schemas
        self._execution_timeout_seconds = execution_timeout_seconds
        self._verification_timeout_seconds = verification_timeout_seconds
        self._verify_on_demand = verify_on_demand
        self.action_names = tuple(self._specs)

    def contact_reply_allowed(
        self, turn: ConversationTurn, receipt: object
    ) -> bool:
        del turn
        call = getattr(receipt, "call", None)
        output = getattr(receipt, "output", None)
        return (
            getattr(call, "name", None) in self._specs
            and isinstance(output, dict)
            and output.get("status") == "verified"
        )

    async def prepare(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationToolPreparation:
        spec = self._specs.get(call.name)
        if spec is None:
            raise ConversationConflict("MCP gateway action is unavailable")
        validate_schema_value(
            call.arguments, spec.descriptor.input_schema, "arguments"
        )
        execute_arguments = _project_arguments(
            call.arguments, spec.execute_argument_bindings
        )
        observe_arguments = _project_arguments(
            call.arguments, spec.observe_argument_bindings
        )
        schemas = self._provider_input_schemas
        execute_schema = schemas.get((spec.execute_tool_name, "execute"))
        observe_schema = schemas.get((spec.observe_tool_name, "observe"))
        cause: Exception | None = None
        if (
            (execute_schema is None or observe_schema is None)
            and self._verify_on_demand is not None
        ):
            owner = getattr(self._verify_on_demand, "__self__", None)
            verify_with_cause: Callable[[], Awaitable[Any]] | None = getattr(owner, "_verify_on_demand_result", None)
            try:
                if callable(verify_with_cause) and self._verify_on_demand == getattr(
                    owner, "_verify_on_demand", None
                ):
                    verified_schemas, cause = await verify_with_cause()
                else:
                    verified_schemas = await self._verify_on_demand()
                    cause = getattr(owner, "_last_verify_error", None)
            except Exception:
                self._provider_input_schemas = {}
                raise
            updated = dict(verified_schemas)
            self._provider_input_schemas = updated
            execute_schema = updated.get((spec.execute_tool_name, "execute"))
            observe_schema = updated.get((spec.observe_tool_name, "observe"))
        if execute_schema is None or observe_schema is None:
            if isinstance(cause, (McpGatewayUnavailable, McpGatewayToolUnreachable)):
                raise ConversationConflict(
                    "MCP gateway catalog was not verified"
                ) from cause
            raise ConversationConflict("MCP gateway catalog was not verified")
        validate_schema_value(
            execute_arguments,
            execute_schema,
            "execute_arguments",
            provider_schema=True,
        )
        validate_schema_value(
            observe_arguments,
            observe_schema,
            "observe_arguments",
            provider_schema=True,
        )
        if (spec.execute_tool_name == "aide2_zelfontwikkeling_en_herstel"
                and execute_arguments.get("actie") == "stel_kern_pr_voor"):
            from eva.operations.aide2_practice import bind_proposal
            if not bind_proposal(turn, execute_arguments):
                raise ConversationConflict("a matching failed private skill trial is required")
        return engine().mcp_plan(
            spec, call.arguments, execute_arguments, observe_arguments, self, ConversationToolPreparation
        )


class McpGatewayToolAdapter:
    """Call gateway tools while Eva retains authority and durable replay fences."""

    def __init__(
        self,
        config: McpGatewayConfig,
        specs: tuple[McpGatewayToolSpec, ...],
    ) -> None:
        if not specs:
            raise ValueError("MCP gateway tool catalog cannot be empty")
        execute_names = [item.execute_tool_name for item in specs]
        if len(execute_names) != len(set(execute_names)):
            raise ValueError("MCP gateway execute route is duplicated")
        self._config = config
        self._by_execute_name = {item.execute_tool_name: item for item in specs}
        self._verified_input_schemas: dict[tuple[str, str], dict[str, JsonValue]] = {}
        self._verified_output_schemas: dict[str, dict[str, JsonValue]] = {}
        self._last_verify_error: McpGatewayUnavailable | McpGatewayToolUnreachable | None = None
        self._verify_lock = threading.Lock()

    def _all_schemas_verified(self) -> bool:
        schemas = self._verified_input_schemas
        return all(
            (spec.execute_tool_name, "execute") in schemas
            and (spec.observe_tool_name, "observe") in schemas
            for spec in self._by_execute_name.values()
        )

    @staticmethod
    def conversation_tools(
        specs: tuple[McpGatewayToolSpec, ...],
    ) -> tuple[ConversationToolDescriptor, ...]:
        return tuple(
            replace(item.descriptor, completion_guidance="Provider response only, not independent proof of an effect.")
            if item.operation_kind == "invoke" and not item.descriptor.completion_guidance else item.descriptor
            for item in specs
        )

    async def _verify_on_demand_result(
        self,
    ) -> tuple[
        dict[tuple[str, str], dict[str, JsonValue]],
        McpGatewayUnavailable | McpGatewayToolUnreachable | None,
    ]:
        if self._all_schemas_verified():
            return dict(self._verified_input_schemas), None
        state_lock = threading.Lock()
        state = {"cancelled": False, "acquired": False}

        def acquire_lock() -> None:
            self._verify_lock.acquire()
            with state_lock:
                if state["cancelled"]:
                    self._verify_lock.release()
                    return
                state["acquired"] = True

        try:
            await asyncio.to_thread(acquire_lock)
        except BaseException:
            with state_lock:
                state["cancelled"] = True
                should_release = state["acquired"]
                state["acquired"] = False
            if should_release:
                self._verify_lock.release()
            raise
        try:
            if self._all_schemas_verified():
                return dict(self._verified_input_schemas), None
            try:
                await self._verify_catalog(preserve_on_unavailable=True)
            except (McpGatewayUnavailable, McpGatewayToolUnreachable) as exc:
                return dict(self._verified_input_schemas), exc
            return dict(self._verified_input_schemas), None
        finally:
            self._verify_lock.release()

    async def _verify_on_demand(self) -> dict[tuple[str, str], dict[str, JsonValue]]:
        schemas, _ = await self._verify_on_demand_result()
        return schemas

    def planner(self, *, allow_unverified: bool = False) -> McpGatewayToolPlanner:
        if not self._verified_input_schemas and not allow_unverified:
            raise RuntimeError("MCP gateway catalog must be verified before use")
        operation_timeout = (
            self._config.request_timeout_seconds
            + _ORCHESTRATOR_TIMEOUT_MARGIN_SECONDS
        )
        return McpGatewayToolPlanner(
            tuple(self._by_execute_name.values()),
            dict(self._verified_input_schemas),
            execution_timeout_seconds=operation_timeout,
            verification_timeout_seconds=operation_timeout,
            verify_on_demand=self._verify_on_demand if allow_unverified else None,
        )

    async def verify_catalog(self) -> dict[str, str]:
        return await self._verify_catalog(preserve_on_unavailable=False)

    async def _verify_catalog(self, *, preserve_on_unavailable: bool = False) -> dict[str, str]:
        try:
            rows: list[Any] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            while True:
                query = {"include_pagination": "true", "limit": "50"}
                if cursor is not None:
                    query["cursor"] = cursor
                page = await asyncio.to_thread(
                    self._request_json, "GET", "/tools?" + parse.urlencode(query), None
                )
                cursor = engine().mcp_catalog_page(page, rows, seen_cursors)
                if cursor is None:
                    break
            verified, input_schemas, output_schemas, unreachable_error = engine().mcp_verify_catalog(
                rows, self._by_execute_name.values(), McpGatewayToolUnreachable
            )
        except Exception as exc:
            if preserve_on_unavailable and isinstance(exc, McpGatewayUnavailable):
                self._last_verify_error = exc
                raise
            # A rejected re-admission must not leave an earlier catalog usable.
            self._verified_input_schemas = {}
            self._verified_output_schemas = {}
            self._last_verify_error = (
                exc if isinstance(exc, McpGatewayUnavailable) else None
            )
            raise
        self._verified_input_schemas = input_schemas
        self._verified_output_schemas = output_schemas
        if unreachable_error is not None:
            self._last_verify_error = unreachable_error
            raise unreachable_error
        self._last_verify_error = None
        return verified

    async def execute(self, command: ToolRequest) -> ToolDispatchResult:
        spec = self._by_execute_name.get(command.tool_name)
        if spec is None:
            raise ValueError("MCP gateway command is unsupported")
        self._validate_request_binding(command, spec)
        execute_schema = self._verified_input_schemas.get(
            (spec.execute_tool_name, "execute")
        )
        if execute_schema is None:
            raise RuntimeError("MCP gateway execute catalog is not verified")
        validate_schema_value(
            command.arguments,
            execute_schema,
            "execute_arguments",
            provider_schema=True,
        )
        if spec.operation_kind == "read":
            # The durable observe phase owns the read, including crash recovery.
            # Never invoke an effect merely because a provider calls it read-only.
            return engine().mcp_dispatch(command, spec, None, ToolDispatchResult)
        from eva.adapters.postgres.connector_results import captured_call, bounded_result
        def invoke():
            value = self._call_tool(spec.execute_tool_name, command.arguments,
                engine().mcp_rpc_id(command, "execute", spec.execute_tool_name, command.arguments))
            schema = self._verified_output_schemas.get(spec.execute_tool_name)
            if spec.operation_kind == "invoke" and schema is not None:
                validate_schema_value(value, schema, "invoke_output", provider_schema=True)
            return value
        output = await asyncio.to_thread(captured_call, command, "invoke", invoke) if spec.operation_kind == "invoke" else await asyncio.to_thread(invoke)
        if spec.operation_kind == "invoke":
            output_schema = self._verified_output_schemas.get(spec.execute_tool_name)
            if output_schema is not None:
                validate_schema_value(
                    output, output_schema, "invoke_output", provider_schema=True,
                )
            output = bounded_result(command, "invoke", output)
        return engine().mcp_dispatch(command, spec, output, ToolDispatchResult)

    async def observe(
        self,
        command: ToolRequest,
        dispatch: ToolDispatchResult | None,
    ) -> ToolProofObservation:
        spec = self._by_execute_name.get(command.tool_name)
        if spec is None:
            raise ValueError("MCP gateway command is unsupported")
        self._validate_request_binding(command, spec)
        if spec.operation_kind == "invoke":
            # Recover only a fully sealed capture; never reinvoke an uncertain effect.
            if dispatch is None:
                from eva.adapters.postgres.connector_results import recovered_result, bounded_result
                recovered = recovered_result(command, "invoke")
                if recovered is not None:
                    output = bounded_result(command, "invoke", recovered)
                    dispatch = engine().mcp_dispatch(command, spec, output, ToolDispatchResult)
            return engine().mcp_invocation(command, spec, dispatch, ToolProofObservation)
        observe_tool_name = command.observation_tool_name or spec.observe_tool_name
        observe_arguments = (
            command.observation_arguments
            if command.observation_arguments is not None
            else command.arguments
        )
        observe_schema = self._verified_input_schemas.get(
            (spec.observe_tool_name, "observe")
        )
        if observe_schema is None:
            raise RuntimeError("MCP gateway observe catalog is not verified")
        validate_schema_value(
            observe_arguments,
            observe_schema,
            "observe_arguments",
            provider_schema=True,
        )
        from eva.adapters.postgres.connector_results import captured_call, bounded_result
        def observe_call():
            value = self._call_tool(observe_tool_name, observe_arguments,
                engine().mcp_rpc_id(command, "observe", observe_tool_name, observe_arguments),
                **({"preserve_read_error": True} if spec.operation_kind == "read" else {}))
            schema = self._verified_output_schemas.get(observe_tool_name)
            if spec.operation_kind == "read" and "eva_mcp_read_error" not in value and schema is not None:
                validate_schema_value(value, schema, "observe_output",
                    provider_schema=spec.contract in {"EvaMcpGatewayProvider/v3", "EvaMcpGatewayProvider/v4"})
            return value
        output = await asyncio.to_thread(captured_call, command, "read", observe_call) if spec.operation_kind == "read" else await asyncio.to_thread(observe_call)
        if spec.operation_kind == "read" and "eva_mcp_read_error" in output:
            return engine().mcp_observation(spec, output, ToolProofObservation)
        output_schema = self._verified_output_schemas.get(observe_tool_name)
        if output_schema is not None:
            validate_schema_value(
                output,
                output_schema,
                "observe_output",
                provider_schema=spec.contract in {"EvaMcpGatewayProvider/v3", "EvaMcpGatewayProvider/v4"},
            )
        if spec.operation_kind == "read":
            output = bounded_result(command, "read", output)
        return engine().mcp_observation(spec, output, ToolProofObservation)

    @staticmethod
    def _validate_request_binding(command: ToolRequest, spec: McpGatewayToolSpec) -> None:
        engine().mcp_request(command, spec)

    async def list_tools_mcp(self) -> list[dict[str, Any]]:
        """List gateway tools via the official `mcp` Python SDK (`ClientSession` + `streamable_http_client`)."""
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        hdrs = {"Authorization": f"Bearer {self._config.bearer_token}"}
        if self._config.session_id is not None:
            hdrs["Mcp-Session-Id"] = self._config.session_id
        url = self._config.base_url.rstrip("/") + "/mcp"
        async with httpx2.AsyncClient(headers=hdrs, timeout=float(self._config.request_timeout_seconds)) as hc:
            async with streamable_http_client(url, http_client=hc) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    res = await session.list_tools()
                    return [
                        {
                            "name": t.name, "description": t.description or "", "inputSchema": t.input_schema,
                            "annotations": t.annotations.model_dump(by_alias=True, exclude_none=True) if t.annotations else {},
                        }
                        for t in res.tools
                    ]

    async def call_tool_mcp(
        self,
        tool_name: str,
        arguments: dict[str, JsonValue],
        *,
        preserve_read_error: bool = False,
    ) -> dict[str, JsonValue]:
        """Invoke a gateway tool via the official `mcp` Python SDK (`ClientSession` + `streamable_http_client`)."""
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        hdrs = {"Authorization": f"Bearer {self._config.bearer_token}"}
        if self._config.session_id is not None:
            hdrs["Mcp-Session-Id"] = self._config.session_id
        url = self._config.base_url.rstrip("/") + "/mcp"
        async with httpx2.AsyncClient(headers=hdrs, timeout=float(self._config.request_timeout_seconds)) as hc:
            async with streamable_http_client(url, http_client=hc) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    res = await session.call_tool(tool_name, dict(arguments))
        return engine().mcp_result(res, None, preserve_read_error, ToolExecutionRejected)

    def _call_tool(
        self,
        tool_name: str,
        arguments: dict[str, JsonValue],
        rpc_id: str,
        *, preserve_read_error: bool = False,
    ) -> dict[str, JsonValue]:
        inproc = _lookup_inprocess_gateway_dispatcher(
            self._config.base_url, self._config.bearer_token
        )
        if inproc is not None:
            raw_out = inproc(tool_name, dict(arguments))
            if not isinstance(raw_out, dict) or "eva_mcp_read_error" in raw_out:
                raise RuntimeError("MCP gateway JSON tool output is invalid")
            validate_json_value(raw_out)
            return raw_out
        try:
            return asyncio.run(self.call_tool_mcp(tool_name, arguments, preserve_read_error=preserve_read_error))
        except (ToolExecutionRejected, RuntimeError):
            raise
        except Exception as mcp_exc:
            # Fall back to `/rpc` only when a legacy mock server in unit tests does not expose `/mcp` (HTTP 404/405).
            msg_low = str(mcp_exc).lower()
            if not any(code in msg_low for code in ("404", "405", "not found", "method not allowed")):
                if isinstance(mcp_exc, (ConnectionError, TimeoutError)):
                    raise McpGatewayUnavailable() from mcp_exc
        response = self._request_json(
            "POST",
            "/rpc",
            {
                "id": rpc_id,
                "jsonrpc": "2.0",
                "method": "tools/call",
                # The standard MCP metadata survives ContextForge's internal
                # request-ID changes. It binds a reconnect to the same durable
                # operation without altering the registered tool arguments.
                "params": {"arguments": arguments, "name": tool_name,
                           "_meta": {"eva_effect_key": canonical_sha256({'rpc_id': rpc_id})}},
            },
        )
        return engine().mcp_result(response, rpc_id, preserve_read_error, ToolExecutionRejected)

    def _request_json(
        self, method: str, path: str, payload: dict[str, JsonValue] | None
    ) -> Any:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._config.bearer_token}",
            "Content-Type": "application/json",
        }
        if method == "POST" and path == "/rpc" and self._config.session_id is not None:
            headers["Mcp-Session-Id"] = self._config.session_id
        request = urllib_request.Request(
            self._config.base_url.rstrip("/") + path,
            data=body,
            method=method,
            headers=headers,
        )
        try:
            with urllib_request.urlopen(
                request, timeout=self._config.request_timeout_seconds
            ) as response:
                raw = response.read(2_097_153)
        except error.HTTPError as exc:
            raise RuntimeError(f"MCP gateway request failed ({exc.code})") from exc
        except (error.URLError, TimeoutError, ConnectionError) as exc:
            raise McpGatewayUnavailable() from exc
        if len(raw) > 2_097_152:
            raise RuntimeError("MCP gateway response is too large")
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("MCP gateway returned invalid JSON") from exc


def mcp_gateway_catalog_binding(
    row: dict[str, Any],
    *,
    contract: str = "EvaMcpGatewayProvider/v1",
) -> dict[str, JsonValue]:
    return engine().mcp_catalog_row(row, contract, McpGatewayToolUnreachable)


def _project_arguments(
    arguments: dict[str, JsonValue], bindings: tuple[McpGatewayArgumentBinding, ...]
) -> dict[str, JsonValue]:
    return engine().mcp_arguments(arguments, bindings)


def _invocation_request_sha256(command: ToolRequest) -> str:
    return engine().mcp_request_hash(command)


__all__ = [
    "McpGatewayArgumentBinding",
    "McpGatewayConfig",
    "McpGatewayProofBinding",
    "McpGatewayToolAdapter",
    "McpGatewayToolPlanner",
    "McpGatewayToolSpec",
    "McpGatewayToolUnreachable",
    "McpGatewayUnavailable",
    "mcp_gateway_catalog_binding",
]
