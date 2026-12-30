"""Opt-in runtime provider for tools discovered through one MCP gateway."""

from __future__ import annotations

from eva.application.task_runtime import engine as native

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from copy import copy
import json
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
from eva.application.guest_conversation import guest_turn  # noqa: F401 - native authorization
from eva.application.conversation import (
    ConversationConflict, ConversationToolDescriptor, ConversationTurn,  # noqa: F401 - native authorization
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
        native().gateway_catalog_policy(
            self.specs, self.principal_sha256_allowlist, False, self.browser_client is not None)

    def authorize_turn(self, turn: ConversationTurn) -> None:
        native().gateway_authorize(globals(), self, turn)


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
        rules = native()
        configuration = rules.gateway_settings(os.environ)
        if configuration is None:
            return None
        base_url, token_file, catalog_file, additional_catalog_file, allow_plain, principals = configuration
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
        browser_client = None
        controller = _environment_value("EVA_BROWSER_CONTROL_URL")
        dedicated = rules.gateway_catalog_policy(specs, principals, bool(additional_catalog_file), False)
        if controller and dedicated:
            control_token_file = _environment_value("EVA_BROWSER_CONTROL_TOKEN_FILE")
            if not control_token_file:
                raise RuntimeError("managed browser controller token is required")
            browser_client = BrowserSessionClient(controller, read_runtime_secret_file(
                control_token_file, setting_name="EVA_BROWSER_CONTROL_TOKEN_FILE"))
        settings = McpGatewayProviderSettings(
            base_url=base_url,
            bearer_token=token,
            allow_plain_http=allow_plain,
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
