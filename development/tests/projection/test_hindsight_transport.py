"""Both Hindsight transports use the same bounded response policy."""
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from tests.projection.test_hindsight import _conversation_document, _query

from eva.adapters.projection import hindsight as hs


@pytest.fixture(params=["pool", "stdlib"])
def transport(request, monkeypatch):
    state = SimpleNamespace(code=200, chunks=(), closed=0, reads=[], requests=[])

    def chunks():
        state.reads.append(None)
        return iter(state.chunks)

    @contextmanager
    def stream(method, url, *, content, headers, timeout):
        state.requests.append((method, url, content, headers, timeout))
        try:
            yield SimpleNamespace(status_code=state.code, iter_bytes=chunks)
        finally:
            state.closed += 1

    class Connection:
        def __init__(self, host, port, *, timeout):
            assert (host, port) == ("::1", 3456)
            self.timeout = timeout

        def request(self, method, path, *, body, headers):
            state.requests.append((method, "http://[::1]:3456" + path, body, headers, self.timeout))

        def getresponse(self):
            return SimpleNamespace(status=state.code, read=self.read)

        def read(self, n):
            state.reads.append(n)
            return b"".join(state.chunks)[:n]

        def close(self):
            state.closed += 1

    pool = SimpleNamespace(stream=stream) if request.param == "pool" else None
    monkeypatch.setattr(hs, "_get_pooled_hindsight_client", lambda origin: pool)
    monkeypatch.setattr(hs, "_load_httpx_module", lambda: None)
    monkeypatch.setattr(hs.http.client, "HTTPConnection", Connection)
    state.url = "http://[::1]:3456/base/"
    state.engine = hs.HindsightMemoryEngine(hs.HindsightProjectionConfig(state.url))
    return state


def test_reader_exact_byte_boundary_and_split_utf8(transport, monkeypatch):
    t = transport
    raw = '{"x":"🌍","n":1.2345678901234567}'.encode()
    t.chunks = [b"", raw[:7], raw[7:8], b"", raw[8:]]
    monkeypatch.setattr(hs, "_MAX_RESPONSE_BYTES", len(raw))
    result = t.engine._request("POST", "/test", {"town": "Delft"})
    assert result == (200, json.loads(raw))
    assert t.requests[0][:3] == ("POST", "http://[::1]:3456/base/test", b'{"town":"Delft"}')
    assert hs.hindsight_http_json_request(t.url, "get", "/test", max_bytes=len(raw)) == result
    t.chunks.append(b" ")
    with pytest.raises(hs.HindsightProjectionProtocolError, match="too large"):
        t.engine._request("GET", "/test")
    assert hs.hindsight_http_json_request(t.url, "GET", "/test", max_bytes=len(raw)) == (0, {})
    assert t.closed == 4


def test_status_precedes_read_and_detail_is_bounded(transport):
    t = transport
    t.code = 503
    with pytest.raises(hs.HindsightProjectionUnavailable, match="HTTP 503"):
        t.engine.health()
    t.code = 307
    assert hs.hindsight_http_json_request(t.url, "GET", "/test") == (0, {})
    assert not t.reads
    t.code = 404
    t.chunks = [b"A" * 2047, b"\xffprivate"]
    with pytest.raises(hs.HindsightProjectionProtocolError) as error:
        t.engine.health()
    assert str(error.value).endswith("A" * 2047 + "\ufffd")
    t.chunks = [b'{"missing":true}']
    expected = (404, {"missing": True})
    assert t.engine._request("GET", "/test", allowed_statuses=frozenset({404})) == expected
    assert hs.hindsight_http_json_request(t.url, "GET", "/test") == expected
    assert t.closed == 5


@pytest.mark.parametrize("body", [b"\xff", b"{", b"\xef\xbb\xbf{}", "{}".encode("utf-16"), b"[]"])
def test_strict_schema_and_soft_knowledge_errors(transport, body):
    t = transport
    t.chunks = [body]
    with pytest.raises(hs.HindsightProjectionProtocolError):
        t.engine._request("GET", "/test")
    assert hs.hindsight_http_json_request(t.url, "GET", "/test") == (200 if body == b"[]" else 0, {})
    assert t.closed == 2


@pytest.mark.parametrize("style", [None, "checked style"])
def test_owner_card_reuses_one_authorized_style_read(monkeypatch, style):
    host = hs.HindsightMemoryEngine(hs.HindsightProjectionConfig("http://[::1]:1234"))
    reads = []
    monkeypatch.setattr(host, "ensure_bank", lambda *_: "bank")
    monkeypatch.setattr(host, "_recall_response", lambda *_: [])
    monkeypatch.setattr(host, "_recall_style_mirror", lambda *args: reads.append(args) or style)
    query = _query()
    card = host._standalone_person_card(query)
    assert card["style_mirror"] == style
    assert reads == [("bank", query.principal_id)]


def test_card_deduplicates_visible_prefixes_after_cleanup():
    prefix = "🌍" * 360
    values = ["Nu  en\tdan. | Where: private", "nu en dan", prefix + "x", prefix + "y", "Einde"]
    memory = SimpleNamespace(confirmed_facts=[SimpleNamespace(value={"text": v}) for v in values])
    assert hs.native_text().hindsight_card(memory) == ["Nu en dan.", prefix + "…", "Einde"]


def test_repeated_candidate_ids_are_hashed_only_once_per_call():
    seen = []
    ids = ("hindsight:a", "hindsight:b")
    recall = SimpleNamespace(selected=[SimpleNamespace(fact_id=ids[0])], excluded_reasons={ids[1]: "scope"})
    items = [{"id": name, "scores": {"final": 0.9}, "text": "PRIVATE"} for name in "ab"]

    def digest(value):
        seen.append(value)
        return hs.canonical_sha256(value)

    event = hs.native_text().hindsight_selection(_query(), items, recall, digest)
    assert all(seen.count(value) == 1 for value in ids)
    assert event["selected"] == [hs.canonical_sha256(ids[0])]
    assert event["explicit_exclusions"] == {hs.canonical_sha256(ids[1]): "scope"}
    assert "PRIVATE" not in json.dumps(event)


@pytest.mark.parametrize("linked", [True, False])
def test_invalidation_preserves_audience_key_and_fences_old_reads(linked):
    host = hs.HindsightMemoryEngine(
        hs.HindsightProjectionConfig("http://[::1]:1234"),
        private_alias_resolver=(lambda _: ("alias",)) if linked else None,
    )
    query = _query()
    prefix = hs.canonical_sha256([
        query.tenant_id, query.installation_id, query.principal_id, query.audience.audience_id
    ]) + ":"
    key = host._fast_presence_key(query)
    assert key.startswith(prefix)
    document = _conversation_document()
    assert host._audience_key(document) == prefix
    entry = (0.0, host._empty_presence(query))
    host._fast_presence_cache.update({key: entry, "other": entry})
    with host._cache_lock:
        host._invalidate_presence_locked(None, document)
        assert host._fast_presence_generation == 1
        assert host._retain_generation_by_bank == {}
        assert key not in host._fast_presence_cache
        assert ("other" in host._fast_presence_cache) is not linked
        host._invalidate_presence_locked("bank")
        assert host._fast_presence_generation == 2
        assert not host._fast_presence_cache
        assert host._retain_generation_by_bank == {"bank": 1}
