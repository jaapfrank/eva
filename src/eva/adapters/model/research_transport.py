"""Owned async HTTP I/O behind the existing synchronous research interface."""
from __future__ import annotations

import asyncio
from io import BytesIO
import json
import logging
from time import monotonic
import urllib.error
import urllib.request

import httpx2

from eva.adapters.model.contracts import ConversationModelError, ConversationModelDeadlineExceeded
from eva.application.cancellation import run_cancellable

LOG = logging.getLogger("eva.adapters.model.research_timing")
LOG.setLevel(logging.INFO)
LOG.propagate = False
if not LOG.handlers:
    LOG.addHandler(logging.StreamHandler())


class ResearchTiming:
    """Bounded, content-free observation of native research SSE arrival times."""

    EVENTS = frozenset({"response.created", "response.web_search_call.in_progress",
        "response.web_search_call.searching", "response.web_search_call.completed",
        "response.output_text.delta", "response.completed", "response.failed", "error"})

    def __init__(self):
        self.started = monotonic()
        self.buffer = b""
        self.discard_line = False
        self.events = {}
        self.headers_ms = None

    def elapsed(self):
        return round((monotonic() - self.started) * 1000)

    def feed(self, chunk):
        # Never log payloads. Skip oversized lines without retaining their bytes.
        for part in chunk.splitlines(keepends=True):
            ended = part.endswith(b"\n")
            if not self.discard_line:
                if len(self.buffer) + len(part) > 65536:
                    self.buffer = b""
                    self.discard_line = True
                else:
                    self.buffer += part
            if not ended:
                continue
            line, self.buffer = self.buffer, b""
            discard, self.discard_line = self.discard_line, False
            if discard or not line.startswith(b"data:"):
                continue
            try:
                event = json.loads(line[5:])
            except (ValueError, UnicodeError):
                continue
            kind = event.get("type") if isinstance(event, dict) else None
            if isinstance(kind, str) and kind in self.EVENTS:
                stats = self.events.setdefault(kind, {"first_ms": self.elapsed(), "count": 0})
                stats["count"] += 1
                stats["last_ms"] = self.elapsed()

    def finish(self, outcome):
        LOG.info("research_transport_timing %s", json.dumps({
            "outcome": outcome, "elapsed_ms": self.elapsed(),
            "headers_ms": self.headers_ms, "events": self.events,
        }, separators=(",", ":")))


def open_research_response(
    request: urllib.request.Request, *, deadline: float, maximum_bytes: int,
) -> BytesIO:
    """Close owned network resources before returning bytes or raising.

    No synchronous provider thread is spawned here. Cancellation of the owning
    request interrupts headers or body reads through the existing shared signal.
    Local closure does not attest that a remote provider has stopped computing.
    """
    timing = ResearchTiming()
    outcome = "failed"

    async def read() -> bytes:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining):
            async with httpx2.AsyncClient(
                transport=httpx2.AsyncHTTPTransport(retries=0),
                timeout=httpx2.Timeout(remaining), trust_env=False,
                follow_redirects=False,
            ) as client:
                async with client.stream(
                    request.get_method(), request.full_url,
                    headers=dict(request.header_items()), content=request.data,
                ) as response:
                    timing.headers_ms = timing.elapsed()
                    failed = not 200 <= response.status_code < 300
                    limit = 1024 if failed else maximum_bytes
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        timing.feed(chunk)
                        total += len(chunk)
                        if failed:
                            chunks.append(chunk[:max(0, limit - (total - len(chunk)))])
                            if total >= limit:
                                break
                        elif total > limit:
                            raise ConversationModelError("research response is too large")
                        else:
                            chunks.append(chunk)
                    body = b"".join(chunks)
                    if failed:
                        raise urllib.error.HTTPError(request.full_url, response.status_code,
                            "research provider rejected request", dict(response.headers), BytesIO(body))
                    return body

    try:
        result = BytesIO(asyncio.run(run_cancellable(read)))
        outcome = "succeeded"
        return result
    except (TimeoutError, httpx2.TimeoutException) as error:
        raise ConversationModelDeadlineExceeded("research provider deadline expired") from error
    except httpx2.TransportError as error:
        raise urllib.error.URLError("research provider transport unavailable") from error
    finally:
        timing.finish(outcome)
