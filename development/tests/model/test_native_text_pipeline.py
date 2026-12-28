"""Parity at the provider, authorized catalog and retrieval boundaries."""
import json
from random import Random
from types import SimpleNamespace

import pytest

from eva.adapters.model import openai_codex_provider as provider
from eva.adapters.model import tool_relevance as relevance
from eva.adapters.projection import hindsight
from eva.application.tool_vocabulary import TOOL_PURPOSES

native = pytest.importorskip("eva_text_rs")
pytestmark = pytest.mark.skipif(not hasattr(native, "ProviderStream"), reason="older optional text extension")


def _frame(kind, **fields):
    payload = json.dumps(dict(type=kind, **fields), ensure_ascii=False)
    return b"data: " + payload.encode("utf-8") + b"\r\n\r\n"


def _done(**usage):
    return _frame("response.completed", response=dict(
        status="completed", error=None, output=[{"text": "omitted"}] * 500, usage=usage))


@pytest.mark.parametrize("cut", [1, 13, 4096, 100000])
def test_native_stream_keeps_the_same_receipt_across_chunks(cut):
    payload = (b": ignore\r\n" + _frame("response.output_item.added", item=dict(
        type="message", id="日本", phase="final_answer")) +
        _frame("response.output_text.delta", delta="🌍 café") +
        _done(input_tokens=8, output_tokens=5, total_tokens=13,
              input_tokens_details=dict(cached_tokens=4)).rstrip() + b"\n\ndata: [DONE]")
    reference = provider._PythonSseUsageAttestor()
    actual = provider._RawSseUsageAttestor()
    assert isinstance(actual, provider._NativeSseUsageAttestor)
    for pos in range(0, len(payload), cut):
        for stream in (reference, actual):
            stream.feed(payload[pos:pos + cut])
        assert actual.terminal == reference.terminal
    seen = actual.terminal
    assert actual.finish() == reference.finish()
    assert seen is actual.terminal
    assert actual.cached_tokens == reference.cached_tokens == 4
    assert actual.event_counts == reference.event_counts


@pytest.mark.parametrize("wire", [
    b"data: [1,2,3]\n", b"data: {bad}\n", b"data: \xff\n",
    _done(input_tokens=True, output_tokens=2, total_tokens=3),
    _done(input_tokens=2, output_tokens=-1, total_tokens=1),
    _done(input_tokens=2, output_tokens=2, total_tokens=9),
    _frame("response.completed", response=dict(status="failed", usage={})),
    _frame("response.completed", response=dict(status="completed", error={}, usage={})),
    _done(input_tokens=1, output_tokens=1, total_tokens=2) + _frame("response.output_text.delta"),
])
def test_malformed_provider_data_never_produces_a_receipt(wire):
    for instance in (provider._PythonSseUsageAttestor(), provider._RawSseUsageAttestor()):
        with pytest.raises(provider.CodexProviderError, match="protocol"):
            instance.feed(wire)
        assert instance.terminal is None


def test_completion_without_newline_and_late_error_invalidate_authority():
    attestor = provider._RawSseUsageAttestor()
    attestor.feed(_done(input_tokens=2, output_tokens=1, total_tokens=3).rstrip())
    assert attestor.terminal is None
    assert attestor.finish().total_tokens == 3
    with pytest.raises(provider.CodexProviderError):
        attestor.feed(_frame("response.completed"))
    assert attestor.terminal is None
    with pytest.raises(provider.CodexProviderError):
        attestor.finish()


def test_selection_preserves_authorized_order_and_unicode_semantics():
    rng = Random(31)
    terms = ["hôtel", "netwerk", "café", "kalender", "vergadering", "bonnen",
             "fiets", "mail", "blauw", "AGENDA", "x2_y3", "ßeta", "日本語の文章"]
    catalog = {name: SimpleNamespace(description=text) for name, text in TOOL_PURPOSES.items()}
    for n in range(12):
        catalog[f"tool_{n}"] = SimpleNamespace(description=" ".join(rng.choices(terms, k=3)))
    for _ in range(120):
        available = {name: catalog[name] for name in rng.sample(list(catalog), rng.randrange(len(catalog)))}
        text = " ".join(rng.choices(terms, k=4))
        query = relevance._words(text)
        assert relevance._rank(text, available) == relevance._rank_terms(query, available)


def test_native_query_preserves_edges_and_unicode_boundaries(monkeypatch):
    rng = Random(401)
    samples = ["🚲" * 511, "a" * 24000, "korte vraag", "試験\n" * 170, "e\u0301" * 999,
               "<|endoftext|>" * 900, "tel " * 499, "tel " * 500]
    samples.extend("".join(rng.choices("A中文🙂👍è \n🇳🇱؟", k=1200)) for _ in range(30))
    encoding = hindsight._recall_tokenizer()
    for sample in samples:
        answer = hindsight._bounded_recall_query(sample)
        assert len(encoding.encode_ordinary(answer)) <= 500
        with monkeypatch.context() as patch:
            patch.setattr(hindsight, "native_recall_text", lambda *_: None)
            assert answer == hindsight._bounded_recall_query(sample)


@pytest.mark.parametrize("separator", [b"\r", b"\n", b"\r\n"])
@pytest.mark.parametrize("pattern", ["duplicate", "failure", "phase"])
def test_optional_sse_space_cannot_hide_a_contradiction(separator, pattern):
    done = _done(input_tokens=2, output_tokens=1, total_tokens=3)
    if pattern == "duplicate":
        wire = done + done.replace(b"data: ", b"data:")
    elif pattern == "failure":
        wire = _frame("response.failed").replace(b"data: ", b"data:") + done
    else:
        def message(phase):
            return _frame("response.output_item.added", item=dict(id="same", type="message", phase=phase))

        wire = message("commentary").replace(b"data: ", b"data:") + message("final_answer") + done
    wire = wire.replace(b"\r\n", separator)
    for instance in (provider._PythonSseUsageAttestor(), provider._RawSseUsageAttestor()):
        with pytest.raises(provider.CodexProviderError, match="protocol"):
            for byte in wire:
                instance.feed(bytes([byte]))
            instance.finish()
        assert instance.terminal is None
