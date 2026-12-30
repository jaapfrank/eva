"""A session must keep bounded evidence after releasing the upstream body."""
import asyncio
import gc
import weakref

import httpx2
import pytest

from eva.adapters.model.openai_codex_provider import (
    CodexProviderError,
    OpenAICodexProvider,
    OpenAICodexProviderSettings,
    RawUsageAttestation,
)


def test_closed_stream_is_collectible_before_session_drops_its_usage_receipt():
    endpoint = "https://codex.test/responses"
    data = (
        b'data: {"type":"response.completed","response":{"status":"completed","error":null,'
        b'"output":[],"usage":{"input_tokens":8,"output_tokens":5,"total_tokens":13}}}\n\n'
    )

    class Body(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield data

    bodies = []

    async def network(request):
        body = Body()
        bodies.append(weakref.ref(body))
        return httpx2.Response(200, stream=body, request=request)

    async def run():
        provider = OpenAICodexProvider(
            OpenAICodexProviderSettings(endpoint, "gpt-5.4-mini"),
            credential_loader=lambda: ("access", "account"),
            network_transport=httpx2.MockTransport(network),
        )
        async with provider as session:
            count = await session._transport.handle_async_request(
                httpx2.Request("POST", endpoint + "/input_tokens", json={})
            )
            assert count.json()["input_tokens"] == 258
            request = httpx2.Request("POST", endpoint, json={
                "model": "gpt-5.4-mini", "store": False, "stream": True,
                "instructions": "Answer briefly.", "input": [{"role": "user", "content": "hello"}],
            })
            response = await session._transport.handle_async_request(request)
            assert await response.aread() == data
            await response.aclose()
            del response
            gc.collect()
            assert len(bodies) == 1 and bodies[0]() is None
            assert session.model_requests == session.local_count_requests == 1
            assert session.local_stream_closed is None
        assert session.local_stream_closed is True
        assert session.consume_raw_usage() == RawUsageAttestation(8, 5, 13)
        assert session.observation["received_bytes"] == len(data)
        assert session.observation["completed_events"] == 1
        with pytest.raises(CodexProviderError, match="protocol"):
            session.consume_raw_usage()

    asyncio.run(run())
