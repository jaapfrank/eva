"""Shared, bounded Pydantic/OpenAI provider for Eva's Codex access lease.

This module owns transport compatibility only.  It deliberately knows nothing
about conversations, tools, durable actions, or provider execution.  Callers
give the returned public Pydantic ``Model`` to an ``Agent`` and retain all
authority over external effects themselves.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
import hashlib
import json
from time import monotonic
from types import TracebackType
from typing import Any, Literal, cast
from uuid import uuid4

import httpx2
from eva.application.request_measurement import RequestMeasurement, RequestShape
from eva.application.task_runtime import engine
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

from eva.adapters.model.openai_endpoint import responses_base_url
from eva.adapters.local_tokenizer import native_text


CredentialLoader = Callable[[], tuple[str, str]]
FailureCategory = Literal[
    "configuration",
    "credentials_rejected",
    "deadline",
    "protocol",
    "request_too_large",
    "response_too_large",
    "unavailable",
    "rate_limited",
]



def _codex_dependencies():
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIResponsesModel
    from pydantic_ai.native_tools import NATIVE_TOOL_TYPES
    from pydantic_ai.profiles.openai import openai_model_profile
    from pydantic_ai.providers.openai import OpenAIProvider

    return AsyncOpenAI, OpenAIResponsesModel, NATIVE_TOOL_TYPES, openai_model_profile, OpenAIProvider


def warm_codex_dependencies() -> None:
    """Prepare voice imports. Leave lazy resources untouched for local-only use."""
    _codex_dependencies()


class CodexProviderError(RuntimeError):
    """A provider failure whose message is safe to expose to product code."""

    def __init__(self, category: FailureCategory, *, provider_event: dict[str, object] | None = None,
                 http_error: BaseException | None = None) -> None:
        self.category = category
        self._diagnostic = self._safe_provider_failure(provider_event)
        if self._diagnostic is None and http_error is not None:
            self._diagnostic = self._safe_http_failure(http_error)
        super().__init__(f"Codex provider {category.replace('_', ' ')}")

    @property
    def diagnostic(self) -> dict[str, str | int | float | None] | None:
        """Safe structured labels only; never the upstream message or body."""
        return dict(self._diagnostic) if self._diagnostic is not None else None


    @staticmethod
    def _safe_http_failure(error: BaseException) -> dict[str, str | int | float | None] | None:
        return native_text().provider_http_failure(error)

    @staticmethod
    def _safe_provider_failure(event: dict[str, object] | None) -> dict[str, str | None] | None:
        return native_text().provider_failure(event)


@dataclass(frozen=True, slots=True)
class RawUsageAttestation:
    """Usage read from the unique raw ``response.completed`` SSE event."""

    input_tokens: int
    output_tokens: int
    total_tokens: int

    def __post_init__(self) -> None:
        native_text().provider_validate_usage(self.input_tokens, self.output_tokens, self.total_tokens)

    @classmethod
    def read(cls, usage: Any) -> tuple[RawUsageAttestation, int | None]:
        return native_text().provider_usage(cls, usage)


@dataclass(frozen=True, slots=True)
class OpenAICodexProviderSettings:
    """One release-owned model phase; prompts cannot alter these bounds."""

    endpoint: str
    model_name: str
    timeout_seconds: float = 30.0
    reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] = "medium"
    maximum_request_bytes: int = 8 * 1024 * 1024
    maximum_response_bytes: int = 8 * 1024 * 1024
    namespace_functions: bool = False

    def __post_init__(self) -> None:
        responses_base_url(
            self.endpoint,
            invalid_error="Codex endpoint must end in /responses",
        )
        engine().provider_settings(self, None, None)


def _RawSseUsageAttestor():
    """Standalone decoder for recorded SSE streams outside an HTTP session."""
    return engine().ProviderLedger.standalone()


def _remaining(deadline: float) -> float:
    value = deadline - monotonic()
    if value <= 0:
        raise CodexProviderError("deadline")
    return value


async def _close_resource(resource, ledger, stream_id=None) -> None:
    ledger.begin_close(stream_id)
    success = False
    try:
        await resource.aclose()
        success = True
    finally:
        ledger.end_close(stream_id, success)


class _AttestedStreamingBody(httpx2.AsyncByteStream):
    """Stream without retaining the transport or any previous response bodies."""

    def __init__(self, stream: httpx2.AsyncByteStream, deadline: float, ledger, stream_id: int) -> None:
        self._stream = stream
        self._deadline = deadline
        self._ledger = ledger
        self._id = stream_id

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        iterator = self._stream.__aiter__()
        while True:
            try:
                async with asyncio.timeout(_remaining(self._deadline)):
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                break
            except TimeoutError as error:
                await self.aclose()
                raise CodexProviderError("deadline") from error
            if not self._ledger.receive(self._id, chunk, False):
                await self.aclose()
                raise CodexProviderError("response_too_large")
            yield chunk
        self._ledger.receive(self._id, b"", True)

    async def aclose(self) -> None:
        await _close_resource(self._stream, self._ledger, self._id)


class _CodexTransport(httpx2.AsyncBaseTransport):
    """Bound one SDK model phase and retain its raw terminal usage."""

    def __init__(
        self,
        *,
        deadline: float,
        maximum_request_bytes: int,
        maximum_response_bytes: int,
        network: httpx2.AsyncBaseTransport | None,
        namespace_functions: bool = False,
    ) -> None:
        self._deadline = deadline
        self._namespace_functions = namespace_functions
        self._network = network or httpx2.AsyncHTTPTransport(retries=0)
        self.measurement: RequestMeasurement | None = None
        self.ledger = engine().ProviderLedger(maximum_request_bytes, maximum_response_bytes, monotonic())

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        try:
            async with asyncio.timeout(_remaining(self._deadline)):
                content = await request.aread()
        except TimeoutError as error:
            raise CodexProviderError("deadline") from error
        is_model_request, estimate = self.ledger.request(request.url.path, len(content))
        if estimate is not None:
            return httpx2.Response(
                200,
                json={
                    "object": "response.input_tokens",
                    "input_tokens": estimate,
                },
                request=request,
            )
        if is_model_request:
            request, shape = _project_sdk_request(request, self._namespace_functions)
            self.ledger.check_size(len(request.content))
            self.measurement = RequestMeasurement(shape, route="sdk")
        try:
            async with asyncio.timeout(_remaining(self._deadline)):
                self.ledger.dispatched(monotonic())
                response = await self._network.handle_async_request(request)
        except TimeoutError as error:
            raise CodexProviderError("deadline") from error
        try:
            stream_id = self.ledger.headers(monotonic(), response.status_code, is_model_request,
                                            response.headers.get("content-length"))
        except CodexProviderError:
            await response.aclose()
            raise
        body = _AttestedStreamingBody(cast(httpx2.AsyncByteStream, response.stream),
                                     self._deadline, self.ledger, stream_id)
        return httpx2.Response(
            response.status_code,
            headers=response.headers,
            stream=body,
            request=request,
            extensions=response.extensions,
            history=response.history,
        )

    async def aclose(self) -> None:
        await _close_resource(self._network, self.ledger)


def _codex_compatible_request(
    request: httpx2.Request, *, namespace_functions: bool = False, projected: dict[str, Any] | None = None,
) -> httpx2.Request:
    """Project Pydantic's public Responses request onto the Codex endpoint."""

    # Explicit callers inspecting the full projected dictionary still receive
    # its original fields. The transport only needs anonymous counters.
    return _project_sdk_request(request, namespace_functions, projected)[0]


def _project_sdk_request(
    request: httpx2.Request, namespace_functions: bool, projected: dict[str, Any] | None = None,
) -> tuple[httpx2.Request, RequestShape]:
    from eva.adapters.model.codex_projection import project

    encoded, cache_key, shape = project(request, namespace_functions, projected)
    headers = dict(request.headers)
    headers.pop("content-length", None)
    # The pinned Codex client routes ChatGPT's prompt cache by session-id,
    # matching its body prompt_cache_key. A fresh session_id per phase defeats
    # that affinity even when Eva supplies a stable, authorized cache scope.
    # This header is routing only; every request still carries its full context
    # and current credential. No previous_response_id or stored state is used.
    headers.pop("session_id", None)
    headers["session-id"] = cache_key if cache_key is not None else str(uuid4())
    return httpx2.Request(
        request.method,
        request.url,
        headers=headers,
        content=encoded,
        extensions=request.extensions,
    ), shape


class _UsedAccessToken:
    """Retain only the digest of the credential used for the model request."""

    def __init__(self) -> None:
        self.sha256: str | None = None

    def retain(self, access_token: str) -> None:
        self.sha256 = hashlib.sha256(access_token.encode()).hexdigest()


class _RotatingAccessToken:
    """Reload the access-only lease per SDK request and pin its account."""

    def __init__(
        self,
        loader: CredentialLoader,
        *,
        account_id: str,
        used_access_token: _UsedAccessToken,
    ) -> None:
        self._loader = loader
        self._account_id = account_id
        self._used_access_token = used_access_token

    async def __call__(self) -> str:
        access_token, account_id = _load_credentials(self._loader)
        if account_id != self._account_id:
            raise CodexProviderError("configuration")
        self._used_access_token.retain(access_token)
        return access_token


class _CodexStreamingModel(Model):
    """Delegate to Pydantic's public streaming API required by Codex."""

    def __init__(self, delegate: Model) -> None:
        super().__init__()
        self._delegate = delegate

    @property
    def supports_deferred_loading(self) -> bool:
        from pydantic_ai.native_tools import NATIVE_TOOL_TYPES

        return NATIVE_TOOL_TYPES["tool_search"] in self.profile.get("supported_native_tools", ())

    @property
    def model_name(self) -> str:
        return self._delegate.model_name

    @property
    def system(self) -> str:
        return self._delegate.system

    @property
    def base_url(self) -> str | None:
        return self._delegate.base_url

    @property
    def provider(self):  # type: ignore[no-untyped-def]
        return self._delegate.provider

    @property
    def profile(self):  # type: ignore[no-untyped-def]
        return self._delegate.profile

    async def count_tokens(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> RequestUsage:
        return await self._delegate.count_tokens(
            messages, model_settings, model_request_parameters
        )

    @staticmethod
    def _compatible_settings(value: ModelSettings | None) -> ModelSettings:
        compatible = dict(value or {})
        compatible.pop("max_tokens", None)
        return cast(ModelSettings, compatible)

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        try:
            async with self.request_stream(
                messages,
                model_settings,
                model_request_parameters,
            ) as streamed:
                async for _event in streamed:
                    pass
                response = streamed.get()
        except Exception as error:
            raise _sanitized(error) from None
        if response.state != "complete":
            raise CodexProviderError("protocol")
        return response

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: Any | None = None,
    ):  # type: ignore[no-untyped-def]
        try:
            async with self._delegate.request_stream(
                messages,
                self._compatible_settings(model_settings),
                model_request_parameters,
                run_context,
            ) as streamed:
                yield streamed
        except Exception as error:
            raise _sanitized(error) from None


@dataclass(frozen=True, slots=True)
class OpenAICodexSession:
    """The one model plus wire attestation for a single bounded phase."""

    model: Model
    _transport: _CodexTransport
    _used_access_token: _UsedAccessToken

    @property
    def observation(self) -> dict[str, Any]:
        return self._transport.ledger.observation(self._transport.measurement)

    @property
    def model_requests(self) -> int:
        return self._transport.ledger.model_requests

    @property
    def local_count_requests(self) -> int:
        return self._transport.ledger.local_count_requests

    @property
    def access_token_sha256(self) -> str | None:
        """Digest of the access token actually supplied to the SDK request."""

        return self._used_access_token.sha256

    def consume_raw_usage(self) -> RawUsageAttestation:
        return self._transport.ledger.consume_attestation()

    @property
    def local_stream_closed(self) -> bool | None:
        """Local owned body/transport close only; never remote provider quiescence."""
        return self._transport.ledger.local_stream_closed


class OpenAICodexProvider:
    """Async lifecycle for exactly one bounded Pydantic model phase."""

    def __init__(
        self,
        settings: OpenAICodexProviderSettings,
        *,
        credential_loader: CredentialLoader,
        network_transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._credential_loader = credential_loader
        self._network_transport = network_transport
        self._http_client: httpx2.AsyncClient | None = None
        self._sdk_client: Any | None = None
        self._session: OpenAICodexSession | None = None

    async def __aenter__(self) -> OpenAICodexSession:
        if self._session is not None:
            raise RuntimeError("Codex provider lifecycle is already open")
        _access_token, account_id = _load_credentials(self._credential_loader)
        try:
            (AsyncOpenAI, OpenAIResponsesModel, NATIVE_TOOL_TYPES,
             openai_model_profile, OpenAIProvider) = _codex_dependencies()
        except ImportError as error:
            raise CodexProviderError("configuration") from error
        deadline = monotonic() + self._settings.timeout_seconds
        used_access_token = _UsedAccessToken()
        transport = _CodexTransport(
            deadline=deadline,
            maximum_request_bytes=self._settings.maximum_request_bytes,
            maximum_response_bytes=self._settings.maximum_response_bytes,
            network=self._network_transport,
            namespace_functions=self._settings.namespace_functions,
        )

        http_client = httpx2.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(self._settings.timeout_seconds),
        )
        try:
            sdk_client = AsyncOpenAI(
                api_key=_RotatingAccessToken(
                    self._credential_loader,
                    account_id=account_id,
                    used_access_token=used_access_token,
                ),
                base_url=responses_base_url(
                    self._settings.endpoint,
                    invalid_error="Codex endpoint must end in /responses",
                ),
                default_headers={
                    "OpenAI-Account-ID": account_id,
                    "OpenAI-Beta": "responses=experimental",
                    "Accept-Encoding": "identity",
                    "Origin": "https://chatgpt.com",
                    "User-Agent": "codex_cli_rs/0.0.0 (Eva)",
                    "originator": "codex_cli_rs",
                },
                http_client=http_client,
                max_retries=0,
                timeout=self._settings.timeout_seconds,
            )
            profile = openai_model_profile(self._settings.model_name)
            settings = engine().provider_settings(self._settings, profile, NATIVE_TOOL_TYPES["tool_search"])
            delegate = OpenAIResponsesModel(
                self._settings.model_name,
                provider=OpenAIProvider(openai_client=sdk_client),
                profile=profile,
                settings=settings,
            )
            session = OpenAICodexSession(
                _CodexStreamingModel(delegate), transport, used_access_token
            )
        except BaseException:
            await http_client.aclose()
            raise
        self._http_client = http_client
        self._sdk_client = sdk_client
        self._session = session
        return session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        sdk_client = self._sdk_client
        http_client = self._http_client
        session = self._session
        self._session = None
        self._sdk_client = None
        self._http_client = None
        try:
            if sdk_client is not None:
                await sdk_client.close()
            if http_client is not None and not http_client.is_closed:
                await http_client.aclose()
            if session is not None:
                session._transport.ledger.provider_scope_closed = True
        finally:
            if session is not None and session._transport.measurement is not None:
                session._transport.measurement.finish()
                emit_transport(session.observation)


def _load_credentials(loader: CredentialLoader) -> tuple[str, str]:
    try:
        access_token, account_id = loader()
    except Exception as error:
        raise CodexProviderError("configuration") from error
    if not isinstance(access_token, str) or not access_token:
        raise CodexProviderError("configuration")
    if not isinstance(account_id, str) or not account_id:
        raise CodexProviderError("configuration")
    return access_token, account_id


def _log_provider_failure_origin(error: BaseException) -> None:
    """Record safe origins before SDK group unwrapping replaces exception context."""
    import logging
    records = engine().provider_failure_origin(error)
    logging.getLogger(__name__).warning("codex_failure_origin %s", json.dumps(records, separators=(",", ":")))


def _sanitized(error: BaseException) -> CodexProviderError:
    _log_provider_failure_origin(error)
    return engine().provider_sanitized(error)


__all__ = [
    "CodexProviderError",
    "FailureCategory",
    "OpenAICodexProvider",
    "OpenAICodexProviderSettings",
    "OpenAICodexSession",
    "RawUsageAttestation",
]


def emit_transport(fields: dict[str, Any]) -> None:
    try:
        print(json.dumps({"event": "eva_model_transport", **fields}), flush=True)
    except (OSError, ValueError):
        # A closed diagnostics pipe must not turn a completed request into a retry.
        pass


@contextmanager
def direct_attempt(body: dict[str, Any], *, research: bool):
    measurement = RequestMeasurement(body, route="research" if research else "direct")
    try:
        yield measurement
    finally:
        measurement.finish()
        emit_transport(measurement.observation())
