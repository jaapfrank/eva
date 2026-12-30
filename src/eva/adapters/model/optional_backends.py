"""Upstream PydanticAI providers with explicit credentials and no SDK retries."""
import asyncio
from contextlib import asynccontextmanager
from hmac import compare_digest
from types import MappingProxyType
from typing import cast
from urllib.parse import urlsplit

from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings

from eva.adapters.model.contracts import ConversationModelError
from eva.adapters.model.openai_codex_provider import CodexProviderError
from eva.application.cancellation import WorkInterrupted
from eva.application.task_runtime import engine
from eva.operations.model_provider_settings import LOCAL_MODEL_HOSTS

_PASSTHROUGH = (ConversationModelError, WorkInterrupted, asyncio.CancelledError, KeyboardInterrupt)


def _classify_upstream_provider_error(error: BaseException) -> CodexProviderError | None:
    """Never expose upstream exception text, headers or response bodies."""
    if isinstance(error, CodexProviderError) or (
        type(error) is RuntimeError and str(error) in {"model connection changed", "provider usage is unconfirmed"}
    ):
        return None
    category = engine().provider_optional_category(error, _PASSTHROUGH)
    return CodexProviderError(category, http_error=error) if category else None


class OptionalBackend(WrapperModel):
    supports_deferred_loading = False

    def __init__(self, settings, identifier, *, selected=False, transport=None, max_tokens=2048,
                 admission_check=None, budget_blocked=None):
        self.registry, self.identifier, self.selected = settings, identifier, selected
        self.budget_blocked = budget_blocked
        self.max_tokens = max_tokens
        self.transport = transport
        self.admission_check = admission_check
        self.used = False
        self.row = MappingProxyType({})
        backend = self._make_backend()
        super().__init__(backend)

    def _checked_key(self, client=None):
        row, key = self.registry.connection(self.identifier, selected=self.selected)
        if not self.row:
            self.row = MappingProxyType({k: row[k] for k in ("model", "endpoint", "kind", "workspace_id")})
        elif any(row.get(k) != value for k, value in self.row.items()):
            raise RuntimeError("model connection changed")
        if self.budget_blocked is not None and self.budget_blocked(row):
            raise ConversationModelError("external model spend is disabled")
        if client is not None and not compare_digest(client.api_key, key):
            raise RuntimeError("model connection changed")
        return key

    def _make_backend(self):
        key = self._checked_key()
        import httpx2
        # A local route must not inherit a system proxy for prompts or credentials.
        url = urlsplit(self.row["endpoint"])
        local = url.hostname in LOCAL_MODEL_HOSTS
        self._openai_settings = self.row["kind"] == "openai_compatible" and url.hostname == "api.openai.com"
        # Keep the existing certificate trust configuration for private HTTPS.
        verify = httpx2.create_ssl_context(trust_env=True) if local and url.scheme == "https" else True
        http = httpx2.AsyncClient(transport=self.transport, timeout=60, follow_redirects=False,
                                  trust_env=not local, verify=verify)
        if self.row['kind']=='anthropic':
            from anthropic import AsyncAnthropic
            from pydantic_ai.models.anthropic import AnthropicModel
            from pydantic_ai.providers.anthropic import AnthropicProvider
            headers = ({'anthropic-workspace-id':self.row['workspace_id']} if self.row['workspace_id'] else {})
            self.client=AsyncAnthropic(api_key=key,base_url=self.row['endpoint'],http_client=http,max_retries=0,default_headers=headers)
            backend=AnthropicModel(self.row['model'],provider=AnthropicProvider(anthropic_client=self.client))
        else:
            from openai import AsyncOpenAI
            from pydantic_ai.models.openai import OpenAIChatModel
            from pydantic_ai.providers.openai import OpenAIProvider
            self.client=AsyncOpenAI(api_key=key,base_url=self.row['endpoint'],http_client=http,max_retries=0)
            backend=OpenAIChatModel(self.row['model'],provider=OpenAIProvider(openai_client=self.client))
        return backend

    def _next_backend(self):
        backend = self._make_backend() if self.used else self.wrapped
        self.used = True
        return backend

    def _admit(self, model_settings, client):
        # Configuration is immutable; disable/selection changes stop the next
        # admission. An already dispatched request may still finish.
        if self.admission_check is not None:
            self.admission_check()
        self._checked_key(client)
        values = dict(model_settings or {})
        if not self._openai_settings:
            values = {key: value for key, value in values.items() if not key.startswith("openai_")}
        values["max_tokens"] = self.max_tokens
        return cast(ModelSettings, values)

    @asynccontextmanager
    async def _request_scope(self, model_settings):
        backend = self._next_backend()
        try:
            # Both SDKs own their HTTP client and close it on context exit,
            # including admission failures and cancellation during streaming.
            async with self.client as client:
                yield backend, self._admit(model_settings, client)
        except BaseException as error:
            mapped = _classify_upstream_provider_error(error)
            if mapped is not None:
                raise mapped from None
            raise

    async def request(self, messages, model_settings, model_request_parameters):
        async with self._request_scope(model_settings) as (backend, values):
            result = await backend.request(messages, values, model_request_parameters)
            if result.usage.input_tokens <= 0:
                raise RuntimeError("provider usage is unconfirmed")
            return result

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        async with (
            self._request_scope(model_settings) as (backend, values),
            backend.request_stream(messages, values, model_request_parameters, run_context) as stream,
        ):
            yield stream
            if stream.usage.input_tokens <= 0:
                raise RuntimeError("provider usage is unconfirmed")
