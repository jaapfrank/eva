"""Generic, proof-first tool execution through an authenticated MCP gateway."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
import hmac
import json
import re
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


_GATEWAY_TOOL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,239}")
_ORCHESTRATOR_TIMEOUT_MARGIN_SECONDS = 5
_READ_OBSERVATION_MAX_BYTES = 65_536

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
_GATEWAY_CONTRACTS = {
    "EvaMcpGatewayProvider/v1",
    "EvaMcpGatewayProvider/v2",
    "EvaMcpGatewayProvider/v3",
    "EvaMcpGatewayProvider/v4",
}


@dataclass(frozen=True, slots=True)
class McpGatewayConfig:
    base_url: str
    bearer_token: str = field(repr=False)
    request_timeout_seconds: int = 15
    allow_plain_http: bool = False
    session_id: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        parsed = parse.urlsplit(self.base_url)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path.rstrip("/")
            or parsed.scheme not in {"http", "https"}
            or (parsed.scheme == "http" and not self.allow_plain_http)
        ):
            raise ValueError("MCP gateway URL is invalid")
        if not self.bearer_token or len(self.bearer_token) > 8_192:
            raise ValueError("MCP gateway token is invalid")
        if not 2 <= self.request_timeout_seconds <= 30:
            raise ValueError("MCP gateway timeout is invalid")
        if self.session_id is not None and (
            not isinstance(self.session_id, str)
            or re.fullmatch(r"[a-f0-9]{64}", self.session_id) is None
        ):
            raise ValueError("MCP gateway session identity is invalid")


@dataclass(frozen=True, slots=True)
class McpGatewayProofBinding:
    argument_name: str
    observed_name: str

    def __post_init__(self) -> None:
        if (
            not self.argument_name.isidentifier()
            or not self.observed_name.isidentifier()
            or len(self.argument_name) > 80
            or len(self.observed_name) > 80
        ):
            raise ValueError("MCP gateway proof binding is invalid")


@dataclass(frozen=True, slots=True)
class McpGatewayArgumentBinding:
    """Map one Eva-facing argument to one provider-facing argument."""

    argument_name: str
    provider_name: str

    def __post_init__(self) -> None:
        if (
            not self.argument_name.isidentifier()
            or not self.provider_name.isidentifier()
            or len(self.argument_name) > 80
            or len(self.provider_name) > 80
        ):
            raise ValueError("MCP gateway argument binding is invalid")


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
        if self.contract not in {"EvaMcpGatewayProvider/v3", "EvaMcpGatewayProvider/v4"}:
            if self.operation_kind not in {None, "effect"}:
                raise ValueError("MCP gateway legacy contract requires effect mode")
            object.__setattr__(self, "operation_kind", "effect")
        if (
            self.contract not in _GATEWAY_CONTRACTS
            or self.operation_kind not in {"read", "effect", "invoke"}
            or (self.operation_kind == "invoke" and self.contract != "EvaMcpGatewayProvider/v4")
            or _GATEWAY_TOOL_NAME.fullmatch(self.execute_tool_name) is None
            or _GATEWAY_TOOL_NAME.fullmatch(self.observe_tool_name) is None
            or _GATEWAY_TOOL_NAME.fullmatch(self.execute_catalog_name) is None
            or _GATEWAY_TOOL_NAME.fullmatch(self.observe_catalog_name) is None
            or len(self.execute_catalog_sha256) != 64
            or len(self.observe_catalog_sha256) != 64
            or any(
                character not in "0123456789abcdef"
                for character in self.execute_catalog_sha256
                + self.observe_catalog_sha256
            )
            or (self.operation_kind == "effect" and not self.proof_bindings)
            or len({item.observed_name for item in self.proof_bindings})
            != len(self.proof_bindings)
        ):
            raise ValueError("MCP gateway tool specification is invalid")
        if self.operation_kind in {"read", "invoke"} and (
            self.proof_bindings
            or self.execute_tool_name != self.observe_tool_name
            or self.execute_catalog_name != self.observe_catalog_name
            or self.execute_catalog_sha256 != self.observe_catalog_sha256
            or self.execute_argument_bindings != self.observe_argument_bindings
        ):
            raise ValueError(f"MCP gateway {self.operation_kind} requires one identical pinned route")
        properties = self.descriptor.input_schema["properties"]
        required = self.descriptor.input_schema["required"]
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise ValueError("MCP gateway input requires named fields")
        if self.contract == "EvaMcpGatewayProvider/v1":
            identity = tuple(
                McpGatewayArgumentBinding(name, name) for name in properties
            )
            for field_name in (
                "execute_argument_bindings",
                "observe_argument_bindings",
            ):
                bindings = getattr(self, field_name)
                if not bindings:
                    object.__setattr__(self, field_name, identity)
                elif bindings != identity:
                    raise ValueError(
                        "MCP gateway v1 requires identity argument projection"
                    )
        for bindings in (
            self.execute_argument_bindings,
            self.observe_argument_bindings,
        ):
            if (
                len({item.argument_name for item in bindings}) != len(bindings)
                or len({item.provider_name for item in bindings}) != len(bindings)
                or any(item.argument_name not in properties for item in bindings)
            ):
                raise ValueError("MCP gateway argument projection is invalid")
        if any(item.argument_name not in properties for item in self.proof_bindings):
            raise ValueError("MCP gateway proof input is absent from the tool schema")
        if any(item.argument_name not in required for item in self.proof_bindings):
            raise ValueError("MCP gateway proof input must be required")

    @property
    def configuration_sha256(self) -> str:
        payload: dict[str, JsonValue] = {
            "completion_guidance": self.descriptor.completion_guidance,
            "description": self.descriptor.description,
            "eva_name": self.descriptor.name,
            "execute_catalog_name": self.execute_catalog_name,
            "execute_catalog_sha256": self.execute_catalog_sha256,
            "execute_tool_name": self.execute_tool_name,
            "input_schema": self.descriptor.input_schema,
            "observe_catalog_name": self.observe_catalog_name,
            "observe_catalog_sha256": self.observe_catalog_sha256,
            "observe_tool_name": self.observe_tool_name,
            "proof_bindings": [
                {
                    "argument_name": item.argument_name,
                    "observed_name": item.observed_name,
                }
                for item in self.proof_bindings
            ],
        }
        if self.contract in {"EvaMcpGatewayProvider/v2", "EvaMcpGatewayProvider/v3", "EvaMcpGatewayProvider/v4"}:
            payload["contract"] = self.contract
            payload["execute_argument_bindings"] = [
                {
                    "argument_name": item.argument_name,
                    "provider_name": item.provider_name,
                }
                for item in self.execute_argument_bindings
            ]
            payload["observe_argument_bindings"] = [
                {
                    "argument_name": item.argument_name,
                    "provider_name": item.provider_name,
                }
                for item in self.observe_argument_bindings
            ]
        if self.contract in {"EvaMcpGatewayProvider/v3", "EvaMcpGatewayProvider/v4"}:
            payload["operation_kind"] = self.operation_kind
        return canonical_sha256(payload)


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
        expected: dict[str, JsonValue] = {
            item.observed_name: call.arguments[item.argument_name]
            for item in spec.proof_bindings
        }
        return ConversationToolPreparation(
            tool_name=spec.execute_tool_name,
            arguments=execute_arguments,
            expected_proof=expected,
            observation_tool_name=spec.observe_tool_name,
            observation_arguments=observe_arguments,
            tool_configuration_sha256=spec.configuration_sha256,
            receipt_output={
                "catalog_sha256": spec.execute_catalog_sha256,
                "tool_configuration_sha256": spec.configuration_sha256,
                "transport": "mcp_gateway",
                **({
                    "operation_kind": "invoke",
                    "external_state_verified": False,
                    "result_meaning": "Provider response; not independent external-state readback.",
                } if spec.operation_kind == "invoke" else {}),
            },
            observation_output_key=(
                "result" if spec.operation_kind in {"read", "invoke"} else None
            ),
            execution_timeout_seconds=self._execution_timeout_seconds,
            verification_timeout_seconds=self._verification_timeout_seconds,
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
                if (not isinstance(page, dict) or "nextCursor" not in page
                        or not isinstance(page.get("tools"), list)):
                    raise RuntimeError("MCP gateway catalog page is invalid")
                rows.extend(page["tools"])
                if len(rows) > 1_024:
                    raise RuntimeError("MCP gateway catalog is invalid")
                cursor = page["nextCursor"]
                if cursor is None:
                    break
                if (not isinstance(cursor, str) or not cursor or len(cursor) > 4_096
                        or cursor in seen_cursors or not page["tools"]
                        or len(rows) == 1_024):
                    raise RuntimeError("MCP gateway catalog cursor is invalid")
                seen_cursors.add(cursor)
            by_name: dict[str, dict[str, Any]] = {}
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                    raise RuntimeError("MCP gateway catalog row is invalid")
                name = row["name"]
                if name in by_name:
                    raise RuntimeError("MCP gateway catalog contains duplicate tools")
                by_name[name] = row
            verified: dict[str, str] = {}
            input_schemas: dict[tuple[str, str], dict[str, JsonValue]] = {}
            output_schemas: dict[str, dict[str, JsonValue]] = {}
            unreachable_error: McpGatewayToolUnreachable | None = None
            for spec in self._by_execute_name.values():
                spec_verified: dict[str, str] = {}
                spec_inputs: dict[tuple[str, str], dict[str, JsonValue]] = {}
                spec_outputs: dict[str, dict[str, JsonValue]] = {}
                spec_unreachable = False
                for phase, tool_name, catalog_name, expected_hash, bindings in (
                    (
                        "execute",
                        spec.execute_tool_name,
                        spec.execute_catalog_name,
                        spec.execute_catalog_sha256,
                        spec.execute_argument_bindings,
                    ),
                    (
                        "observe",
                        spec.observe_tool_name,
                        spec.observe_catalog_name,
                        spec.observe_catalog_sha256,
                        spec.observe_argument_bindings,
                    ),
                ):
                    row = by_name.get(catalog_name)
                    if row is None:
                        raise RuntimeError("MCP gateway required tool is absent")
                    try:
                        selected = mcp_gateway_catalog_binding(
                            row, contract=spec.contract
                        )
                    except McpGatewayToolUnreachable as exc:
                        if unreachable_error is None:
                            unreachable_error = exc
                        spec_unreachable = True
                        continue
                    actual_hash = canonical_sha256(selected)
                    if actual_hash != expected_hash:
                        from eva.adapters.connectors.mcp_filesystem_contract import (
                            compatible_filesystem_admission,
                        )
                        admission = compatible_filesystem_admission(
                            row=row, rows=rows, selected=selected,
                            expected_sha256=expected_hash,
                            admitted_schema=spec.descriptor.input_schema,
                            bindings=bindings,
                        )
                        if admission is None:
                            raise RuntimeError(
                                "MCP gateway tool differs from the sealed catalog"
                            )
                        actual_hash = canonical_sha256(admission)
                    spec_verified[catalog_name] = actual_hash
                    input_schema = selected["input_schema"]
                    if not isinstance(input_schema, dict):
                        raise RuntimeError("MCP gateway input schema is invalid")
                    _validate_projection_contract(
                        spec.descriptor.input_schema,
                        input_schema,
                        bindings,
                    )
                    spec_inputs[(tool_name, phase)] = input_schema
                    output_schema = selected.get("output_schema")
                    if output_schema is not None:
                        if not isinstance(output_schema, dict):
                            raise RuntimeError("MCP gateway output schema is invalid")
                        spec_outputs[tool_name] = output_schema
                if not spec_unreachable:
                    verified.update(spec_verified)
                    input_schemas.update(spec_inputs)
                    output_schemas.update(spec_outputs)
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
            return ToolDispatchResult(
                accepted=True,
                provider_ref=spec.configuration_sha256,
                details={"operation_kind": "read", "provider_call_deferred": True},
            )
        from eva.adapters.postgres.connector_results import captured_call, bounded_result
        def invoke():
            value = self._call_tool(spec.execute_tool_name, command.arguments,
                _rpc_id(command, "execute", spec.execute_tool_name, command.arguments))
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
            _validate_bounded_output(output, operation_kind="invoke")
            return ToolDispatchResult(
                accepted=True,
                provider_ref=canonical_sha256(output),
                details={
                    "operation_kind": "invoke",
                    "invocation_response": output,
                    "invocation_request_sha256": _invocation_request_sha256(command),
                    "tool_configuration_sha256": spec.configuration_sha256,
                    "gateway_output_sha256": canonical_sha256(output),
                },
            )
        return ToolDispatchResult(
            accepted=True,
            provider_ref=canonical_sha256(output),
            details={"gateway_output_sha256": canonical_sha256(output)},
        )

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
                    digest = canonical_sha256(output)
                    dispatch = ToolDispatchResult(True, digest, {
                        "operation_kind": "invoke", "invocation_response": output,
                        "invocation_request_sha256": _invocation_request_sha256(command),
                        "tool_configuration_sha256": spec.configuration_sha256,
                        "gateway_output_sha256": digest})
            return self._observe_invocation(command, spec, dispatch)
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
                _rpc_id(command, "observe", observe_tool_name, observe_arguments),
                **({"preserve_read_error": True} if spec.operation_kind == "read" else {}))
            schema = self._verified_output_schemas.get(observe_tool_name)
            if spec.operation_kind == "read" and "eva_mcp_read_error" not in value and schema is not None:
                validate_schema_value(value, schema, "observe_output",
                    provider_schema=spec.contract in {"EvaMcpGatewayProvider/v3", "EvaMcpGatewayProvider/v4"})
            return value
        output = await asyncio.to_thread(captured_call, command, "read", observe_call) if spec.operation_kind == "read" else await asyncio.to_thread(observe_call)
        if spec.operation_kind == "read" and "eva_mcp_read_error" in output:
            return ToolProofObservation("conflict", {}, {
                "source": "mcp_gateway_read_error", "operation_kind": "read",
                "error": output["eva_mcp_read_error"],
            })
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
            _validate_bounded_output(output, operation_kind="read")
            return ToolProofObservation(
                "verified",
                {},
                {
                    "observation": output,
                    "observation_sha256": canonical_sha256(output),
                    "source": "mcp_gateway_read",
                },
            )
        observed: dict[str, JsonValue] = {}
        for binding in spec.proof_bindings:
            if binding.observed_name not in output:
                raise RuntimeError("MCP gateway readback omitted required proof")
            observed[binding.observed_name] = output[binding.observed_name]
        return ToolProofObservation(
            "verified",
            observed,
            {
                "observation_sha256": canonical_sha256(output),
                "source": "mcp_gateway_readback",
            },
        )

    @staticmethod
    def _observe_invocation(
        command: ToolRequest,
        spec: McpGatewayToolSpec,
        dispatch: ToolDispatchResult | None,
    ) -> ToolProofObservation:
        if dispatch is None or "invocation_response" not in dispatch.details:
            return ToolProofObservation(
                "pending", {},
                {
                    "source": "mcp_gateway_invocation_response",
                    "external_state_verified": False,
                    "reason": "Durable invocation response is missing; automatic replay is unsafe.",
                },
            )
        details = dispatch.details
        output = details["invocation_response"]
        if (
            not dispatch.accepted
            or details.get("operation_kind") != "invoke"
            or details.get("tool_configuration_sha256") != spec.configuration_sha256
            or details.get("invocation_request_sha256") != _invocation_request_sha256(command)
            or not isinstance(output, dict)
        ):
            raise RuntimeError("MCP gateway durable invocation binding differs")
        _validate_bounded_output(output, operation_kind="invoke")
        output_sha256 = canonical_sha256(output)
        if (details.get("gateway_output_sha256") != output_sha256
                or dispatch.provider_ref != output_sha256):
            raise RuntimeError("MCP gateway durable invocation response differs")
        return ToolProofObservation(
            "verified", {},
            {
                "observation": output,
                "observation_sha256": output_sha256,
                "source": "mcp_gateway_invocation_response",
                "external_state_verified": False,
                "invocation_request_sha256": details["invocation_request_sha256"],
                "tool_configuration_sha256": spec.configuration_sha256,
            },
        )

    @staticmethod
    def _validate_request_binding(
        command: ToolRequest, spec: McpGatewayToolSpec
    ) -> None:
        if command.tool_configuration_sha256 != spec.configuration_sha256:
            raise RuntimeError("MCP gateway durable tool binding differs")
        if spec.operation_kind in {"read", "invoke"} and (
            command.arguments != command.observation_arguments
            or command.expected_proof != {}
        ):
            raise RuntimeError(f"MCP gateway durable {spec.operation_kind} binding differs")
        if (
            command.observation_tool_name is None
            and command.observation_arguments is None
            and spec.contract == "EvaMcpGatewayProvider/v1"
        ):
            return
        if (
            command.observation_tool_name != spec.observe_tool_name
            or command.observation_arguments is None
        ):
            raise RuntimeError("MCP gateway durable tool binding differs")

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
        if res.is_error:
            texts = [getattr(b, "text", "")[:4096] for b in (res.content or [])[:2] if getattr(b, "text", "")]
            if preserve_read_error:
                return {"eva_mcp_read_error": {"messages": texts or ["MCP read failed"]}}
            raise ToolExecutionRejected("MCP tool rejected the operation", diagnostic={
                "source": "mcp_gateway_tool_error", "untrusted": True,
                "messages": texts or ["MCP tool reported an error without a text message."],
                "effect_outcome": "unknown",
            })
        if isinstance(res.structured_content, dict):
            if "eva_mcp_read_error" in res.structured_content:
                raise RuntimeError("MCP gateway output uses a reserved key")
            validate_json_value(res.structured_content)
            return res.structured_content
        first_txt = getattr(res.content[0], "text", "") if res.content else "{}"
        try:
            decoded = json.loads(first_txt)
        except json.JSONDecodeError:
            decoded = {"text": first_txt}
        if not isinstance(decoded, dict) or "eva_mcp_read_error" in decoded:
            raise RuntimeError("MCP gateway JSON tool output is invalid")
        validate_json_value(decoded)
        return decoded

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
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != rpc_id
        ):
            raise RuntimeError("MCP gateway returned an invalid RPC envelope")
        if response.get("error") is not None:
            raise ToolExecutionRejected("MCP gateway rejected the tool call")
        result = response.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("MCP gateway returned no tool result")
        if result.get("isError") is True:
            blocks = result.get("content", [])
            texts = [item["text"][:4096] for item in blocks[:2]
                     if isinstance(item, dict) and item.get("type") == "text"
                     and isinstance(item.get("text"), str)] if isinstance(blocks, list) else []
            if preserve_read_error:
                # A tool-level read error is an observed outcome, not an unknown
                # write effect. Keep bounded provider text as untrusted data.
                return {"eva_mcp_read_error": {"messages": texts or ["MCP read failed"]}}
            raise ToolExecutionRejected("MCP tool rejected the operation", diagnostic={
                "source": "mcp_gateway_tool_error", "untrusted": True,
                "messages": texts or ["MCP tool reported an error without a text message."],
                "effect_outcome": "unknown",
            })
        structured = result.get("structuredContent")
        if structured is not None:
            if not isinstance(structured, dict):
                raise RuntimeError("MCP gateway structured output is invalid")
            if "eva_mcp_read_error" in structured:
                raise RuntimeError("MCP gateway output uses a reserved key")
            validate_json_value(structured)
            return structured
        content = result.get("content")
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "text"
            or not isinstance(content[0].get("text"), str)
        ):
            raise RuntimeError("MCP gateway tool output is unsupported")
        text = content[0]["text"]
        if len(text.encode("utf-8")) > 1_048_576:
            raise RuntimeError("MCP gateway tool output is too large")
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            decoded = {"text": text}
        if not isinstance(decoded, dict):
            raise RuntimeError("MCP gateway JSON tool output must be an object")
        if "eva_mcp_read_error" in decoded:
            raise RuntimeError("MCP gateway output uses a reserved key")
        validate_json_value(decoded)
        return decoded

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
    if contract not in _GATEWAY_CONTRACTS:
        raise RuntimeError("MCP gateway catalog contract is invalid")
    input_schema = row.get("input_schema", row.get("inputSchema"))
    integration_type = row.get("integration_type", row.get("integrationType"))
    request_type = row.get("request_type", row.get("requestType"))
    output_schema = row.get("output_schema", row.get("outputSchema"))
    selected: dict[str, JsonValue] = {
        "annotations": row.get("annotations") or {},
        "deprecated": row.get("deprecated") is True,
        "enabled": row.get("enabled") is True,
        "input_schema": input_schema,
        "integration_type": integration_type,
        "name": row.get("name"),
        "reachable": row.get("reachable") is True,
        "request_type": request_type,
        "visibility": row.get("visibility"),
    }
    if contract != "EvaMcpGatewayProvider/v1" and output_schema is not None:
        selected["output_schema"] = output_schema
    validate_json_value(selected)
    if (
        selected["integration_type"] != "MCP"
        or selected["enabled"] is not True
        or selected["deprecated"] is not False
        or selected["visibility"] not in {"private", "team", "public"}
        or not isinstance(input_schema, dict)
    ):
        raise RuntimeError("MCP gateway tool is not safely executable")
    if row.get("reachable") is False:
        raise McpGatewayToolUnreachable("MCP gateway tool is not safely executable: unreachable")
    if selected["reachable"] is not True:
        raise RuntimeError("MCP gateway tool is not safely executable")
    return selected


def _validate_projection_contract(
    eva_schema: dict[str, JsonValue],
    provider_schema: dict[str, JsonValue],
    bindings: tuple[McpGatewayArgumentBinding, ...],
) -> None:
    eva_properties = eva_schema.get("properties")
    eva_required = eva_schema.get("required")
    provider_properties = provider_schema.get("properties", {})
    provider_required = provider_schema.get("required", [])
    provider_additional = provider_schema.get("additionalProperties", True)
    if (
        not isinstance(eva_properties, dict)
        or not isinstance(eva_required, list)
        or not isinstance(provider_properties, dict)
        or not isinstance(provider_required, list)
        or provider_schema.get("type") != "object"
        or not isinstance(provider_additional, (bool, dict))
        or any(not isinstance(item, str) for item in provider_required)
        or len(provider_required) != len(set(provider_required))
        or not set(provider_required).issubset(provider_properties)
    ):
        raise RuntimeError("MCP gateway provider input schema is unsupported")
    by_provider_name = {item.provider_name: item.argument_name for item in bindings}
    if (
        not set(by_provider_name).issubset(provider_properties)
        or not set(provider_required).issubset(by_provider_name)
        or any(not isinstance(name, str) or by_provider_name[name] not in eva_required for name in provider_required)
    ):
        raise RuntimeError("MCP gateway argument projection is incomplete")


def _validate_bounded_output(output: dict[str, JsonValue], *, operation_kind: str) -> None:
    encoded = json.dumps(
        output, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > _READ_OBSERVATION_MAX_BYTES:
        raise RuntimeError(
            f"MCP gateway {operation_kind} result exceeds 65536 bytes; request a smaller result"
        )


def _invocation_request_sha256(command: ToolRequest) -> str:
    return canonical_sha256({
        "thread_id": command.thread_id,
        "operation_id": command.operation_id,
        "tool_name": command.tool_name,
        "arguments": command.arguments,
        "observation_tool_name": command.observation_tool_name,
        "observation_arguments": command.observation_arguments,
        "expected_proof": command.expected_proof,
        "tool_configuration_sha256": command.tool_configuration_sha256,
    })


def _rpc_id(
    request: ToolRequest,
    phase: str,
    tool_name: str,
    arguments: dict[str, JsonValue],
) -> str:
    return canonical_sha256(
        {
            "arguments": arguments,
            "operation_id": request.operation_id,
            "phase": phase,
            "tool_configuration_sha256": request.tool_configuration_sha256,
            "tool_name": tool_name,
        }
    )[:32]


def _project_arguments(
    arguments: dict[str, JsonValue],
    bindings: tuple[McpGatewayArgumentBinding, ...],
) -> dict[str, JsonValue]:
    projected = {
        binding.provider_name: arguments[binding.argument_name]
        for binding in bindings
        if binding.argument_name in arguments
    }
    validate_json_value(projected)
    return projected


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
