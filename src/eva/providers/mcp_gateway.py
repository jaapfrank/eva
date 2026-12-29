"""Opt-in runtime provider for tools discovered through one MCP gateway."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from copy import copy
import hashlib
import json
import re
import os

import sqlalchemy as sa

from eva.adapters.connectors.mcp_gateway import (
    McpGatewayArgumentBinding,
    McpGatewayConfig,
    McpGatewayProofBinding,
    McpGatewayToolAdapter,
    McpGatewayToolSpec,
)
from eva.adapters.postgres.external_conversation_tools import (
    PostgresExternalConversationTools,
)
from eva.application.guest_conversation import guest_turn
from eva.application.conversation import (
    ConversationConflict, ConversationToolDescriptor, ConversationTurn,
)
from eva.adapters.credentials.runtime_files import read_runtime_secret_file
from eva.adapters.local_tokenizer import native_text
from eva.adapters.connectors.browser_autostart import BrowserAutostartConfig, ManagedBrowserAutostart, managed_browser_session_id
from eva.adapters.connectors.browser_session import BrowserSessionClient
from eva.adapters.connectors.mcp_registration import canonical_mcp_endpoint
from eva.application.schema_validation import validate_schema_value
from eva.providers.contracts import ProviderContribution


@dataclass(frozen=True, slots=True)
class McpGatewayProviderSettings:
    base_url: str
    bearer_token: str = field(repr=False)
    allow_plain_http: bool
    specs: tuple[McpGatewayToolSpec, ...]
    principal_sha256_allowlist: tuple[str, ...]
    browser_client: BrowserSessionClient | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (
            not self.principal_sha256_allowlist
            or any(re.fullmatch(r"[0-9a-f]{64}", value) is None
                   for value in self.principal_sha256_allowlist)
            or len(set(self.principal_sha256_allowlist)) != len(self.principal_sha256_allowlist)
        ):
            raise ValueError("MCP gateway principal allowlist is invalid")
        if self.browser_client is not None and (
            len(self.principal_sha256_allowlist) != 1 or not self.specs
            or any(spec.operation_kind != "invoke" or not spec.descriptor.name.startswith("browser_") for spec in self.specs)
        ):
            raise ValueError("managed direct browser requires a dedicated single-owner catalog")

    def authorize_turn(self, turn: ConversationTurn) -> None:
        principal = hashlib.sha256(turn.principal_id.encode("utf-8")).hexdigest()
        if (
            guest_turn(turn) or turn.audience.kind != "private_person"
            or turn.audience.principal_id != turn.principal_id
            or principal not in self.principal_sha256_allowlist
        ):
            raise ConversationConflict("MCP gateway is unavailable for this audience")


class _ManagedDirectBrowserAdapter(McpGatewayToolAdapter):
    """Reuse the managed-browser lifecycle only for a configured single-owner catalog."""
    def __init__(self, config, specs, *, client, principal_sha256):
        super().__init__(config, specs)
        from eva.adapters.connectors.browser_autostart import direct_browser_owner_binding
        self._owner_binding = direct_browser_owner_binding(principal_sha256,config.base_url,client.origin)
        self._browser = ManagedBrowserAutostart(
            BrowserAutostartConfig(canonical_mcp_endpoint(config.base_url), client), self._owner_binding)

    async def execute(self, command):
        spec = self._by_execute_name.get(command.tool_name)
        if spec is None:
            return await super().execute(command)
        self._validate_request_binding(command, spec)
        schema = self._verified_input_schemas.get((spec.execute_tool_name, "execute"))
        if schema is None:
            raise RuntimeError("MCP gateway execute catalog is not verified")
        validate_schema_value(command.arguments, schema, "execute_arguments", provider_schema=True)
        from eva.adapters.postgres.connector_results import recovered_result
        if recovered_result(command, "invoke") is not None:
            return await super().execute(command)
        revision = await self._browser.ensure_available(self._owner_binding)
        # Never mutate shared configuration: concurrent calls keep their own generation.
        adapter = copy(self)
        adapter._config = replace(self._config, session_id=managed_browser_session_id(
            self._config.bearer_token, self._owner_binding, revision))
        return await McpGatewayToolAdapter.execute(adapter, command)


def _environment_value(name: str) -> str:
    return os.environ.get(name, "").strip()


def parse_mcp_gateway_catalog(raw: str) -> tuple[McpGatewayToolSpec, ...]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("MCP gateway catalog is invalid JSON") from exc
    try:
        return native_text().gateway_catalog(
            payload, McpGatewayToolSpec, ConversationToolDescriptor,
            McpGatewayArgumentBinding, McpGatewayProofBinding,
        )
    except ValueError as exc:
        raise RuntimeError("MCP gateway tool configuration is invalid") from exc


class McpGatewayProviderFactory:
    """Load only explicitly selected, hash-bound gateway tools."""

    provider_id = "mcp_gateway"
    execution_sources = ("adapters/connectors/mcp_filesystem_contract.py", "application/guest_conversation.py")

    @staticmethod
    def load_settings() -> McpGatewayProviderSettings | None:
        if "EVA_MCP_GATEWAY_TOKEN" in os.environ:
            raise RuntimeError(
                "EVA_MCP_GATEWAY_TOKEN is forbidden; use EVA_MCP_GATEWAY_TOKEN_FILE"
            )
        base_url = _environment_value("EVA_MCP_GATEWAY_URL")
        token_file = _environment_value("EVA_MCP_GATEWAY_TOKEN_FILE")
        catalog_file = _environment_value("EVA_MCP_GATEWAY_CATALOG_FILE")
        additional_catalog_file = _environment_value("EVA_MCP_GATEWAY_ADDITIONAL_CATALOG_FILE")
        if (not catalog_file and not additional_catalog_file
                and _environment_value('EVA_MCP_AUTONOMY_MANDATE_FILE')
                and _environment_value('EVA_MCP_REGISTRATION_TOKEN_FILE')):
            # The separately composed autonomy factory validates its full
            # configuration and discovers actual tools; no dummy catalog.
            return None
        configured = (bool(base_url), bool(token_file), bool(catalog_file))
        if not any(configured) and not additional_catalog_file:
            return None
        if not all(configured):
            raise RuntimeError("MCP gateway provider configuration is incomplete")
        allow_plain_raw = _environment_value(
            "EVA_MCP_GATEWAY_ALLOW_PLAIN_HTTP"
        ).casefold()
        if allow_plain_raw not in {"false", "true"}:
            raise RuntimeError("EVA_MCP_GATEWAY_ALLOW_PLAIN_HTTP is invalid")
        principals = tuple(sorted(set(filter(None, (
            item.strip() for item in _environment_value(
                "EVA_MCP_GATEWAY_PRINCIPAL_SHA256_ALLOWLIST"
            ).split(",")
        )))))
        if not principals or any(re.fullmatch(r"[0-9a-f]{64}", p) is None for p in principals):
            raise RuntimeError("MCP gateway principal allowlist is required and must contain SHA-256 values")
        token = read_runtime_secret_file(
            token_file, setting_name="EVA_MCP_GATEWAY_TOKEN_FILE"
        )
        catalog = read_runtime_secret_file(
            catalog_file, setting_name="EVA_MCP_GATEWAY_CATALOG_FILE"
        )
        specs = parse_mcp_gateway_catalog(catalog)
        if additional_catalog_file:
            # Keep each catalog's original contract and immutable tool binding.
            # Adding an invoke tool must not rewrite older effect/read receipts.
            additional = read_runtime_secret_file(
                additional_catalog_file,
                setting_name="EVA_MCP_GATEWAY_ADDITIONAL_CATALOG_FILE",
            )
            specs = (*specs, *parse_mcp_gateway_catalog(additional))
            names = [spec.descriptor.name for spec in specs]
            execute_names = [spec.execute_tool_name for spec in specs]
            if (len(specs) > 128 or len(set(names)) != len(names)
                    or len(set(execute_names)) != len(execute_names)):
                raise RuntimeError("MCP gateway combined catalog contains duplicate tools or exceeds limit")
        browser_client = None
        controller = _environment_value("EVA_BROWSER_CONTROL_URL")
        # Dedicated installer browser catalog: do not reinterpret mixed or
        # multi-principal gateway providers used by existing installations.
        if (controller and len(principals) == 1 and specs
                and all(spec.operation_kind == "invoke" and spec.descriptor.name.startswith("browser_") for spec in specs)):
            control_token_file = _environment_value("EVA_BROWSER_CONTROL_TOKEN_FILE")
            if not control_token_file:
                raise RuntimeError("managed browser controller token is required")
            browser_client = BrowserSessionClient(controller, read_runtime_secret_file(
                control_token_file, setting_name="EVA_BROWSER_CONTROL_TOKEN_FILE"))
        settings = McpGatewayProviderSettings(
            base_url=base_url,
            bearer_token=token,
            allow_plain_http=allow_plain_raw == "true",
            specs=specs,
            principal_sha256_allowlist=principals,
            browser_client=browser_client,
        )
        try:
            McpGatewayConfig(
                settings.base_url,
                settings.bearer_token,
                allow_plain_http=settings.allow_plain_http,
            )
        except ValueError as exc:
            raise RuntimeError("MCP gateway provider URL is invalid") from exc
        return settings

    @staticmethod
    def build(
        settings: McpGatewayProviderSettings, engine: sa.Engine
    ) -> ProviderContribution:
        config = McpGatewayConfig(
                settings.base_url,
                settings.bearer_token,
                allow_plain_http=settings.allow_plain_http,
            )
        adapter = (McpGatewayToolAdapter(config, settings.specs) if settings.browser_client is None else
            _ManagedDirectBrowserAdapter(config, settings.specs, client=settings.browser_client,
                principal_sha256=settings.principal_sha256_allowlist[0]))
        # Uvicorn calls synchronous app factories inside its running event loop.
        # Complete admission in an owned worker loop before exposing any tools.
        allow_unverified = False
        adapter._config = replace(
            config, request_timeout_seconds=min(config.request_timeout_seconds, 3)
        )
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(asyncio.run, adapter.verify_catalog()).result()
        except RuntimeError as exc:
            if (
                (str(exc) == "MCP gateway request failed (401)" and _jwt_token_expired(settings.bearer_token))
                or type(exc).__name__ in {"McpGatewayToolUnreachable", "McpGatewayUnavailable"}
            ):
                allow_unverified = True
            else:
                raise
        finally:
            adapter._config = config
        return ProviderContribution(
            provider_id="mcp_gateway",
            conversation_tools=adapter.conversation_tools(settings.specs),
            external_tools=(
                PostgresExternalConversationTools(
                    engine,
                    adapter.planner(allow_unverified=allow_unverified),
                    adapter,
                    authorize_turn=settings.authorize_turn,
                ),
            ),
        )


def _jwt_token_expired(token: str) -> bool:
    import base64
    import time
    parts = token.strip().split(".")
    if len(parts) != 3:
        return False
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
        exp = claims.get("exp")
        return isinstance(exp, (int, float)) and exp < time.time()
    except Exception:
        return False


__all__ = [
    "McpGatewayProviderFactory",
    "McpGatewayProviderSettings",
    "parse_mcp_gateway_catalog",
]
