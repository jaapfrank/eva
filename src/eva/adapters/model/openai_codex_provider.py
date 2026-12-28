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
import math
import re
from time import monotonic
from types import TracebackType
from typing import Any, Literal, cast
from uuid import uuid4

import httpx2
from eva.application.request_measurement import RequestMeasurement
from pydantic_ai import UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

from eva.adapters.model.openai_endpoint import responses_base_url
from eva.contracts.canonical_json import canonical_json_bytes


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



def warm_codex_dependencies() -> None:
    """Load the existing SDK before voice readiness, without auth or network I/O."""
    from importlib import import_module
    for module in ("openai", "openai.resources.responses",
                   "pydantic_ai.models.openai", "pydantic_ai.native_tools",
                   "pydantic_ai.profiles.openai", "pydantic_ai.providers.openai"):
        import_module(module)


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


    _FAILURE_EVENTS = frozenset({"error", "response.failed", "response.incomplete", "response.cancelled"})
    _ERROR_CODES = frozenset({
        "server_error", "rate_limit_exceeded", "invalid_prompt", "invalid_request_error",
        "subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable",
    })
    _INCOMPLETE_REASONS = frozenset({"max_output_tokens", "content_filter", "steered"})


    _HTTP_ERROR_CODES = _ERROR_CODES | frozenset({
        "insufficient_quota", "context_length_exceeded", "model_not_found",
        "invalid_api_key", "unsupported_parameter", "invalid_value",
    })
    _HTTP_ERROR_TYPES = frozenset({
        "server_error", "internal_error", "api_error", "invalid_request_error",
        "rate_limit_error", "authentication_error", "permission_error",
        "not_found_error", "insufficient_quota", "overloaded_error",
    })

    @classmethod
    def _safe_http_failure(cls, error: BaseException) -> dict[str, str | int | float | None] | None:
        """Use already parsed SDK error fields; never read a response or retry."""
        from datetime import timezone
        from email.utils import parsedate_to_datetime

        pending, seen = [error], set()
        status = code = kind = request_id = retry_after = None
        while pending and len(seen) < 8:
            current = pending.pop(0)
            if id(current) in seen:
                continue
            seen.add(id(current))
            cause = current.__cause__ or current.__context__
            if cause is not None:
                pending.append(cause)
            if isinstance(current, BaseExceptionGroup):
                pending.extend(current.exceptions[:8])
            try:
                current_status = getattr(current, "status_code", None)
                if type(current_status) is not int or not 100 <= current_status <= 599:
                    continue
                if status is None:
                    status = current_status
                if current_status != status:
                    continue
                body = getattr(current, "body", None)
                if isinstance(body, str) and len(body.encode("utf-8", errors="replace")) <= 8192:
                    try:
                        body = json.loads(body)
                    except (ValueError, TypeError):
                        body = None
                if isinstance(body, dict):
                    fields = body.get("error", body)
                    if isinstance(fields, dict):
                        code = fields.get("code") if code is None else code
                        kind = fields.get("type") if kind is None else kind
                request_id = request_id or getattr(current, "request_id", None)
                headers = getattr(current, "headers", None)
                if headers is None:
                    response = getattr(current, "response", None)
                    headers = getattr(response, "headers", None)
                if headers is not None:
                    request_id = request_id or headers.get("x-request-id")
                    retry_after = retry_after or headers.get("retry-after")
            except Exception:
                # Diagnostics must not replace the original failure category.
                continue
        if status is None:
            return None

        def label(value, known):
            if value is None:
                return None, None
            if isinstance(value, str) and value in known:
                return value, None
            return "unrecognized", (hashlib.sha256(value.encode(errors="surrogatepass")).hexdigest()
                                    if isinstance(value, str) else None)

        safe_code, code_hash = label(code, cls._HTTP_ERROR_CODES)
        safe_type, type_hash = label(kind, cls._HTTP_ERROR_TYPES)
        safe_id = None
        id_hash = None
        if isinstance(request_id, str):
            if re.fullmatch(r"req_[A-Za-z0-9_-]{1,128}|[0-9a-fA-F]{32}|"
                            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", request_id):
                safe_id = request_id
            else:
                id_hash = hashlib.sha256(request_id.encode(errors="surrogatepass")).hexdigest()
        seconds = at = retry_hash = None
        if isinstance(retry_after, str):
            if len(retry_after) <= 32 and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", retry_after):
                number = float(retry_after)
                if math.isfinite(number) and 0 <= number <= 604800:
                    seconds = int(number) if number.is_integer() else number
            elif len(retry_after) <= 128:
                try:
                    parsed = parsedate_to_datetime(retry_after)
                    if parsed.tzinfo is not None:
                        at = parsed.astimezone(timezone.utc).isoformat()
                except (TypeError, ValueError, OverflowError):
                    pass
            if seconds is None and at is None:
                retry_hash = hashlib.sha256(retry_after.encode(errors="surrogatepass")).hexdigest()
        return {"event_kind": "http_error", "http_status": status,
            "error_code": safe_code, "error_code_sha256": code_hash,
            "error_type": safe_type, "error_type_sha256": type_hash,
            "provider_request_id": safe_id, "provider_request_id_sha256": id_hash,
            "retry_after_seconds": seconds, "retry_after_at": at,
            "retry_after_sha256": retry_hash}

    @staticmethod
    def _safe_provider_failure(event: dict[str, object] | None) -> dict[str, str | None] | None:
        """Extract allowlisted labels; unknown labels are fingerprinted, not logged."""
        import hashlib

        if (not isinstance(event, dict) or not isinstance(event.get("type"), str)
                or event["type"] not in CodexProviderError._FAILURE_EVENTS):
            return None
        response = event.get("response")
        response = response if isinstance(response, dict) else {}
        error = event.get("error") if event["type"] == "error" else response.get("error")
        error = error if isinstance(error, dict) else event if event["type"] == "error" else {}
        details = response.get("incomplete_details")
        details = details if isinstance(details, dict) else {}

        def label(value: object, known: frozenset[str]) -> tuple[str | None, str | None]:
            if value is None:
                return None, None
            if isinstance(value, str) and value in known:
                return value, None
            # Codes can contain arbitrary provider text. Do not retain unknown values.
            return "unrecognized", hashlib.sha256(value.encode(errors="surrogatepass")).hexdigest() if isinstance(value, str) else None

        code, code_sha256 = label(error.get("code"), CodexProviderError._ERROR_CODES)
        reason, reason_sha256 = label(details.get("reason"), CodexProviderError._INCOMPLETE_REASONS)
        return {"event_kind": event["type"], "error_code": code,
                "error_code_sha256": code_sha256, "incomplete_reason": reason,
                "incomplete_reason_sha256": reason_sha256}

@dataclass(frozen=True, slots=True)
class RawUsageAttestation:
    """Usage read from the unique raw ``response.completed`` SSE event."""

    input_tokens: int
    output_tokens: int
    total_tokens: int

    def __post_init__(self) -> None:
        values = (self.input_tokens, self.output_tokens, self.total_tokens)
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError("raw provider usage is invalid")
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("raw provider usage total is incoherent")

    @classmethod
    def read(cls, usage: Any) -> tuple[RawUsageAttestation, int | None]:
        if not isinstance(usage, dict):
            raise ValueError("provider usage is missing")
        incoming, outgoing, total = usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens")
        if type(incoming) is not int or type(outgoing) is not int or type(total) is not int:
            raise ValueError("provider usage is invalid")
        receipt = cls(incoming, outgoing, total)
        details = usage.get("input_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        return receipt, cached if type(cached) is int and 0 <= cached <= receipt.input_tokens else None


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
        if not self.model_name.strip() or len(self.model_name) > 120:
            raise ValueError("Codex model name is invalid")
        # The caller owns the phase deadline. Background work can use its
        # admitted remaining duration; foreground callers retain their caps.
        if (isinstance(self.timeout_seconds, bool)
                or not isinstance(self.timeout_seconds, (int, float))
                or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ValueError("Codex phase timeout must be positive and finite")
        if self.reasoning_effort not in {"none", "low", "medium", "high", "xhigh", "max"}:
            raise ValueError("Codex reasoning effort is invalid")
        for value in (self.maximum_request_bytes, self.maximum_response_bytes):
            if not 4_096 <= value <= 8 * 1024 * 1024:
                raise ValueError("Codex byte limit is invalid")


class _PythonSseUsageAttestor:
    """Incrementally retain only enough raw SSE to attest terminal usage."""

    def __init__(self) -> None:
        self._pending = bytearray()
        self._terminal: RawUsageAttestation | None = None
        self._completed = False
        # SDK releases may normalize away repeated item phase metadata. Keep
        # only bounded identity hashes, never message content or raw item IDs.
        self._message_phases: dict[bytes, str | None] = {}
        self.cached_tokens: int | None = None
        self.failure: dict[str, str | None] | None = None
        self.event_counts = dict.fromkeys(("sse_events", "text_deltas", "tool_argument_deltas", "reasoning_deltas", "completed_events"), 0)

    def feed(self, chunk: bytes) -> None:
        # Match the SDK's CR, LF and CRLF boundaries. Empty lines have no
        # accounting payload, including the second half of a split CRLF.
        self._pending.extend(chunk.replace(b"\r", b"\n"))
        while True:
            newline = self._pending.find(b"\n")
            if newline < 0:
                return
            raw = bytes(self._pending[:newline]).rstrip(b"\r")
            del self._pending[: newline + 1]
            self._line(raw)

    def finish(self) -> RawUsageAttestation:
        if self._pending:
            raw = bytes(self._pending).rstrip(b"\r")
            self._pending.clear()
            self._line(raw)
        if not self._completed or self._terminal is None:
            raise CodexProviderError("protocol")
        return self._terminal

    @property
    def terminal(self) -> RawUsageAttestation | None:
        """Return the completed receipt as soon as its whole SSE line was read."""

        return self._terminal

    def _message_phase(self, event: dict[str, object]) -> None:
        item = event.get("item")
        if (event.get("type") != "response.output_item.added"
                or not isinstance(item, dict) or item.get("type") != "message"):
            return
        item_id, phase = item.get("id"), item.get("phase")
        if not isinstance(item_id, str) or not item_id or len(item_id) > 256:
            raise CodexProviderError("protocol")
        try:
            identity_bytes = item_id.encode("utf-8")
        except UnicodeError as error:
            raise CodexProviderError("protocol") from error
        if len(identity_bytes) > 256 or phase not in (None, "commentary", "final_answer"):
            raise CodexProviderError("protocol")
        identity = hashlib.sha256(identity_bytes).digest()
        if identity in self._message_phases:
            if self._message_phases[identity] != phase:
                raise CodexProviderError("protocol")
        else:
            if len(self._message_phases) >= 1024:
                raise CodexProviderError("protocol")
            self._message_phases[identity] = phase

    def _line(self, raw: bytes) -> None:
        if not raw.startswith(b"data:"):
            return
        payload = raw[5:].removeprefix(b" ")
        if payload == b"[DONE]":
            return
        if self._completed:
            self._terminal = None
            raise CodexProviderError("protocol")
        try:
            event = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CodexProviderError("protocol") from error
        if not isinstance(event, dict):
            raise CodexProviderError("protocol")
        kind = event.get("type")
        # Fixed counters only: never retain content, tool names or upstream labels.
        self.event_counts["sse_events"] += 1
        counter = {
            "response.output_text.delta": "text_deltas",
            "response.function_call_arguments.delta": "tool_argument_deltas",
            "response.reasoning_text.delta": "reasoning_deltas",
            "response.reasoning_summary_text.delta": "reasoning_deltas",
            "response.completed": "completed_events",
        }.get(kind) if isinstance(kind, str) else None
        if counter is not None:
            self.event_counts[counter] += 1
        if isinstance(kind, str) and kind in CodexProviderError._FAILURE_EVENTS:
            error = CodexProviderError("protocol", provider_event=event)
            self.failure = error.diagnostic
            raise error
        # Enforce raw identity before the SDK can discard a phase update and
        # before this response chunk reaches any model event consumer.
        self._message_phase(event)
        if kind != "response.completed":
            return
        if self._terminal is not None:
            raise CodexProviderError("protocol")
        response = event.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if (
            not isinstance(response, dict)
            or response.get("status") != "completed"
            or response.get("error") is not None
            or not isinstance(usage, dict)
        ):
            raise CodexProviderError("protocol")
        try:
            self._terminal, self.cached_tokens = RawUsageAttestation.read(usage)
        except (TypeError, ValueError) as error:
            raise CodexProviderError("protocol") from error
        self._completed = True


class _NativeSseUsageAttestor:
    """The Rust decoder never forwards deltas to Python for accounting."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._terminal: RawUsageAttestation | None = None
        self.cached_tokens: int | None = None
        self.failure: dict[str, str | int | float | None] | None = None
        self._failed = False

    @property
    def terminal(self) -> RawUsageAttestation | None:
        return self._terminal

    @property
    def event_counts(self) -> dict[str, int]:
        names = ("sse_events", "text_deltas", "tool_argument_deltas", "reasoning_deltas", "completed_events")
        return dict(zip(names, self._stream.counts(), strict=True))

    def feed(self, chunk: bytes) -> None:
        self._consume(chunk, False)

    def finish(self) -> RawUsageAttestation:
        self._consume(b"", True)
        if self._terminal is None:
            raise CodexProviderError("protocol")
        return self._terminal

    def _consume(self, chunk: bytes, final: bool) -> None:
        if self._failed:
            raise CodexProviderError("protocol")
        try:
            result = self._stream.feed(chunk, final)
            if result is None:
                return
            success, data = result
            if success:
                self._terminal, self.cached_tokens = RawUsageAttestation.read(json.loads(data))
                return
            error = CodexProviderError("protocol", provider_event=json.loads(data))
            self.failure = error.diagnostic
            self._failed = True
            raise error
        except (ValueError, TypeError, RecursionError):
            self._terminal = None
            self.cached_tokens = None
            self._failed = True
            raise CodexProviderError("protocol") from None


def _RawSseUsageAttestor() -> _PythonSseUsageAttestor | _NativeSseUsageAttestor:
    """Select once per stream. Never replay a rejected frame on the other route."""
    from eva.adapters.local_tokenizer import native_text

    native = native_text()
    if hasattr(native, "ProviderStream"):
        return _NativeSseUsageAttestor(native.ProviderStream())
    return _PythonSseUsageAttestor()


def _remaining(deadline: float) -> float:
    value = deadline - monotonic()
    if value <= 0:
        raise CodexProviderError("deadline")
    return value


class _AttestedStreamingBody(httpx2.AsyncByteStream):
    """Yield bytes immediately while bounding and attesting the copied stream."""

    def __init__(
        self,
        stream: httpx2.AsyncByteStream,
        *,
        deadline: float,
        maximum_bytes: int,
        attest: bool,
        retain: Callable[[RawUsageAttestation], None],
    ) -> None:
        self._stream = stream
        self._deadline = deadline
        self._maximum_bytes = maximum_bytes
        self._attestor = _RawSseUsageAttestor() if attest else None
        self._retain = retain
        self._retained = False
        self.received_bytes = 0
        self.received_chunks = 0
        self.closed_successfully = False
        self.close_failed = False
        self.closes_in_progress = 0

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        total = 0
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
            total += len(chunk)
            self.received_bytes += len(chunk)
            self.received_chunks += 1
            if total > self._maximum_bytes:
                await self.aclose()
                raise CodexProviderError("response_too_large")
            if self._attestor is not None:
                self._attestor.feed(chunk)
                terminal = self._attestor.terminal
                if terminal is not None and not self._retained:
                    self._retain(terminal)
                    self._retained = True
            yield chunk
        if self._attestor is not None:
            terminal = self._attestor.finish()
            if not self._retained:
                self._retain(terminal)
                self._retained = True

    async def aclose(self) -> None:
        self.closes_in_progress += 1
        try:
            await self._stream.aclose()
        except BaseException:
            self.close_failed = True
            raise
        else:
            self.closed_successfully = True
        finally:
            self.closes_in_progress -= 1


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
        self._maximum_request_bytes = maximum_request_bytes
        self._maximum_response_bytes = maximum_response_bytes
        self._network = network or httpx2.AsyncHTTPTransport(retries=0)
        self.measurement: RequestMeasurement | None = None
        self._model_requests = 0
        self._local_count_requests = 0
        self._attestation: RawUsageAttestation | None = None
        self._consumed = False
        self._streams: list[_AttestedStreamingBody] = []
        self._network_closed = False
        self._network_close_failed = False
        self._network_closes_in_progress = 0
        self.provider_scope_closed = False
        self._started_at = monotonic()
        self._network_started_ms: int | None = None
        self._headers_received_ms: int | None = None
        self._response_status: int | None = None

    @property
    def local_stream_closed(self) -> bool | None:
        return True if (self.provider_scope_closed and self._network_closed
                        and not self._network_close_failed and not self._network_closes_in_progress
                        and self._streams
                        and all(body.closed_successfully and not body.close_failed and not body.closes_in_progress
                                for body in self._streams)) else None

    @property
    def observation(self) -> dict[str, Any]:
        """Expose bounded transport metadata without content or credentials."""
        failure = next((body._attestor.failure for body in self._streams
                        if body._attestor is not None and body._attestor.failure is not None), None)
        completed = next((body._attestor for body in self._streams if body._attestor is not None
                          and body._attestor.terminal is not None), None)
        if self.measurement is not None:
            if completed is not None and self._attestation is not None:
                self.measurement.usage(self._attestation.input_tokens, self._attestation.output_tokens,
                                       completed.cached_tokens)
            else:
                self.measurement.fields.update(input_tokens=None, output_tokens=None, cached_input_tokens=None)
        return {
            **(self.measurement.observation() if self.measurement is not None else {}),
            "network_started_ms": self._network_started_ms,
            "headers_received_ms": self._headers_received_ms,
            "response_status": self._response_status,
            "received_bytes": sum(body.received_bytes for body in self._streams),
            "received_chunks": sum(body.received_chunks for body in self._streams),
            **{key: sum(body._attestor.event_counts[key] for body in self._streams
                        if body._attestor is not None)
               for key in ("sse_events", "text_deltas", "tool_argument_deltas",
                            "reasoning_deltas", "completed_events")},
            **({"provider_failure": dict(failure)} if failure is not None else {}),
        }

    @property
    def model_requests(self) -> int:
        return self._model_requests

    @property
    def local_count_requests(self) -> int:
        return self._local_count_requests

    def consume_attestation(self) -> RawUsageAttestation:
        if (self._consumed or self._model_requests != 1 or self._attestation is None
                or not any(body._attestor is not None and body._attestor.terminal is self._attestation
                           for body in self._streams)):
            raise CodexProviderError("protocol")
        self._consumed = True
        return self._attestation

    def _retain(self, usage: RawUsageAttestation) -> None:
        if self._attestation is not None:
            raise CodexProviderError("protocol")
        self._attestation = usage

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        try:
            async with asyncio.timeout(_remaining(self._deadline)):
                content = await request.aread()
        except TimeoutError as error:
            raise CodexProviderError("deadline") from error
        if len(content) > self._maximum_request_bytes:
            raise CodexProviderError("request_too_large")
        if request.url.path.endswith("/responses/input_tokens"):
            self._local_count_requests += 1
            return httpx2.Response(
                200,
                json={
                    "object": "response.input_tokens",
                    "input_tokens": min(2_000_000, len(content) + 256),
                },
                request=request,
            )
        is_model_request = request.url.path.endswith("/responses")
        if is_model_request:
            self._model_requests += 1
            if self._model_requests != 1:
                raise CodexProviderError("protocol")
            projected: dict[str, Any] = {}
            request = _codex_compatible_request(
                request, namespace_functions=self._namespace_functions, projected=projected
            )
            if len(request.content) > self._maximum_request_bytes:
                raise CodexProviderError("request_too_large")
            self.measurement = RequestMeasurement(projected, route="sdk")
            del projected
        try:
            async with asyncio.timeout(_remaining(self._deadline)):
                self._network_started_ms = round((monotonic() - self._started_at) * 1000)
                response = await self._network.handle_async_request(request)
                self._headers_received_ms = round((monotonic() - self._started_at) * 1000)
                self._response_status = response.status_code
        except TimeoutError as error:
            raise CodexProviderError("deadline") from error
        declared = response.headers.get("content-length")
        if declared is not None:
            try:
                declared_bytes = int(declared)
            except ValueError as error:
                await response.aclose()
                raise CodexProviderError("protocol") from error
            if declared_bytes > self._maximum_response_bytes:
                await response.aclose()
                raise CodexProviderError("response_too_large")
        # Codex can omit Content-Type even though the requested streaming
        # Responses body is valid SSE. The already-admitted model request has
        # ``stream=true``; status plus the strict terminal SSE attestor are the
        # authority, not an optional response header.
        attest = is_model_request and 200 <= response.status_code < 300
        body = _AttestedStreamingBody(
            cast(httpx2.AsyncByteStream, response.stream),
            deadline=self._deadline,
            maximum_bytes=self._maximum_response_bytes,
            attest=attest,
            retain=self._retain,
        )
        self._streams.append(body)
        return httpx2.Response(
            response.status_code,
            headers=response.headers,
            stream=body,
            request=request,
            extensions=response.extensions,
            history=response.history,
        )

    async def aclose(self) -> None:
        self._network_closes_in_progress += 1
        try:
            await self._network.aclose()
        except BaseException:
            self._network_close_failed = True
            raise
        else:
            self._network_closed = True
        finally:
            self._network_closes_in_progress -= 1


def _codex_compatible_request(
    request: httpx2.Request, *, namespace_functions: bool = False, projected: dict[str, Any] | None = None,
) -> httpx2.Request:
    """Project Pydantic's public Responses request onto the Codex endpoint."""

    try:
        body = json.loads(request.content)
    except (httpx2.RequestNotRead, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CodexProviderError("configuration") from error
    allowed = {
        "include",
        "input",
        "instructions",
        "model",
        "parallel_tool_calls",
        "prompt_cache_key",
        "reasoning",
        "store",
        "stream",
        "text",
        "tool_choice",
        "tools",
    }
    if not isinstance(body, dict) or set(body) - allowed:
        raise CodexProviderError("configuration")
    if body.get("store") is not False or body.get("stream") is not True:
        raise CodexProviderError("configuration")
    if body.get("parallel_tool_calls") not in {None, False}:
        raise CodexProviderError("configuration")
    raw_input = body.get("input")
    if not isinstance(raw_input, list) or not raw_input:
        raise CodexProviderError("configuration")
    instructions: list[str] = []
    existing_instructions = body.get("instructions")
    if existing_instructions is not None:
        if not isinstance(existing_instructions, str) or not existing_instructions:
            raise CodexProviderError("configuration")
        instructions.append(existing_instructions)
    projected_input: list[dict[str, Any]] = []
    for item in raw_input:
        if not isinstance(item, dict):
            raise CodexProviderError("configuration")
        if set(item) == {"content", "role"}:
            content, role = item.get("content"), item.get("role")
            if not isinstance(content, str) or not content:
                raise CodexProviderError("configuration")
            if role == "system":
                instructions.append(content)
            elif role in {"user", "assistant"}:
                # SDK history includes assistant text before deferred tool results.
                # Preserve its role and position instead of rejecting a valid continuation.
                projected_input.append(
                    {"content": content, "role": role, "type": "message"}
                )
            else:
                raise CodexProviderError("configuration")
            continue
        if item.get("type") not in {"function_call", "function_call_output"}:
            raise CodexProviderError("configuration")
        projected_input.append(item)
    if not projected_input or not instructions:
        raise CodexProviderError("configuration")
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise CodexProviderError("configuration")
    body["input"] = projected_input
    body["instructions"] = "\n\n".join(instructions)
    body.pop("text", None)
    body["parallel_tool_calls"] = False
    body.setdefault("tool_choice", "auto" if tools else "none")
    body.setdefault("tools", tools)
    if namespace_functions:
        # Pydantic 2.37 only discovers flat function search results. Keep the
        # authorized ExternalToolset registered locally, and defer descriptions
        # at the provider boundary. No tool or execution authority is added.
        from eva.adapters.model.tool_namespaces import deferred_namespaces
        names = {tool["name"] for tool in tools if tool.get("type") == "function"}
        if names:
            body["tools"], namespaces = deferred_namespaces(tools)
            has_deferred = any(
                tool.get("defer_loading") is True
                or (tool.get("type") == "namespace" and any(
                    child.get("defer_loading") is True
                    for child in tool.get("tools", [])
                ))
                for tool in body["tools"]
            )
            if not has_deferred:
                body["tools"] = [
                    tool for tool in body["tools"] if tool.get("type") != "tool_search"
                ]
            elif not any(tool.get("type") == "tool_search" for tool in body["tools"]):
                body["tools"].insert(0, {"type": "tool_search"})
            for item in projected_input:
                if item.get("type") == "function_call" and item.get("name") in names:
                    if item["name"] in namespaces:
                        item["namespace"] = namespaces[item["name"]]
                    else:
                        item.pop("namespace", None)
    if projected is not None:
        projected.update(model=body.get("model"), tools=body["tools"], instructions=body["instructions"])
    encoded = canonical_json_bytes(body)
    headers = dict(request.headers)
    headers.pop("content-length", None)
    # The pinned Codex client routes ChatGPT's prompt cache by session-id,
    # matching its body prompt_cache_key. A fresh session_id per phase defeats
    # that affinity even when Eva supplies a stable, authorized cache scope.
    # This header is routing only; every request still carries its full context
    # and current credential. No previous_response_id or stored state is used.
    cache_key = body.get("prompt_cache_key")
    if cache_key is not None and (
        not isinstance(cache_key, str) or not 1 <= len(cache_key) <= 256
        or any(not 33 <= ord(char) <= 126 for char in cache_key)
    ):
        raise CodexProviderError("configuration")
    headers.pop("session_id", None)
    headers["session-id"] = cache_key if cache_key is not None else str(uuid4())
    return httpx2.Request(
        request.method,
        request.url,
        headers=headers,
        content=encoded,
        extensions=request.extensions,
    )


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
        return self._transport.observation

    @property
    def model_requests(self) -> int:
        return self._transport.model_requests

    @property
    def local_count_requests(self) -> int:
        return self._transport.local_count_requests

    @property
    def access_token_sha256(self) -> str | None:
        """Digest of the access token actually supplied to the SDK request."""

        return self._used_access_token.sha256

    def consume_raw_usage(self) -> RawUsageAttestation:
        return self._transport.consume_attestation()

    @property
    def local_stream_closed(self) -> bool | None:
        """Local owned body/transport close only; never remote provider quiescence."""
        return self._transport.local_stream_closed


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
            from openai import AsyncOpenAI
            from pydantic_ai.models.openai import OpenAIResponsesModel
            from pydantic_ai.native_tools import NATIVE_TOOL_TYPES
            from pydantic_ai.profiles.openai import openai_model_profile
            from pydantic_ai.providers.openai import OpenAIProvider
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
            if self._settings.model_name in {
                "gpt-6-astra",
                "gpt-6-sol",
                "gpt-6-luna",
                "gpt-6.3-astra",
                "gpt-6.2-astra",
                "gpt-6.2-sol",
                "gpt-6.2-luna",
            }:
                # Pydantic 2.37 omits these models' documented hosted tool search.
                # Remove this compatibility override when upstream covers it.
                # https://developers.openai.com/api/docs/guides/tools-tool-search
                # https://developers.openai.com/api/docs/models/gpt-6-luna
                profile["supported_native_tools"] = profile[
                    "supported_native_tools"
                ] | {NATIVE_TOOL_TYPES["tool_search"]}
            profile["openai_responses_supports_reasoning_context"] = False
            delegate = OpenAIResponsesModel(
                self._settings.model_name,
                provider=OpenAIProvider(openai_client=sdk_client),
                profile=profile,
                settings={
                    "openai_reasoning_effort": self._settings.reasoning_effort,
                    **({} if self._settings.reasoning_effort == "none" else {"openai_reasoning_summary": "auto"}),
                    "openai_store": False,
                    # Stateless history must not replay provider item IDs. This
                    # public setting keeps the same contract across SDK releases.
                    "openai_send_reasoning_ids": False,
                    "parallel_tool_calls": False,
                    "timeout": self._settings.timeout_seconds,
                },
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
                session._transport.provider_scope_closed = True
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
    import re

    records, seen, pending = [], set(), [(error, 0)]
    while pending and len(records) < 16:
        current, depth = pending.pop(0)
        if id(current) in seen or depth > 8:
            continue
        seen.add(id(current))
        name = type(current).__name__
        frames, trace, count = [], current.__traceback__, 0
        while trace is not None and count < 128:
            count += 1
            module = trace.tb_frame.f_globals.get("__name__", "")
            function = trace.tb_frame.f_code.co_name
            if (isinstance(module, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,119}", module)
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", function)):
                frames.append({"module": module, "function": function, "line": trace.tb_lineno})
                frames = frames[-4:]
            trace = trace.tb_next
        records.append({"type": name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name) else "UnknownError",
                        "depth": depth, "locations": frames})
        if isinstance(current, BaseExceptionGroup):
            pending.extend((child, depth + 1) for child in current.exceptions[:16])
        cause = current.__cause__ or current.__context__
        if cause is not None:
            pending.append((cause, depth + 1))
    logging.getLogger(__name__).warning("codex_failure_origin %s", json.dumps(records, separators=(",", ":")))


def _sanitized(error: BaseException) -> CodexProviderError:
    _log_provider_failure_origin(error)
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, CodexProviderError):
            return current
        status_code = getattr(current, "status_code", None)
        if status_code in {401, 403}:
            return CodexProviderError("credentials_rejected", http_error=current)
        if status_code == 429:
            return CodexProviderError("rate_limited", http_error=current)
        if status_code == 408 or (
            type(status_code) is int and 500 <= status_code <= 599
        ):
            return CodexProviderError("unavailable", http_error=current)
        if type(status_code) is int:
            return CodexProviderError("protocol", http_error=current)
        if isinstance(current, UnexpectedModelBehavior):
            return CodexProviderError("protocol", http_error=current)
        if isinstance(current, httpx2.ProtocolError):
            return CodexProviderError("protocol", http_error=current)
        if isinstance(
            current,
            (httpx2.TimeoutException, httpx2.TransportError, TimeoutError),
        ):
            return CodexProviderError("unavailable", http_error=current)
        if isinstance(current, ConnectionError):
            return CodexProviderError("unavailable", http_error=current)
        current = current.__cause__ or current.__context__
    return CodexProviderError("protocol", http_error=error)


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
