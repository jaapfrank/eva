"""Parity of the authenticated loopback transport with and without eva_text_rs."""

import json

import pytest

from eva.operations import realtime_voice_codec as codec
from eva.operations.spoken_continuation import Superseded


@pytest.fixture(params=["source", "native"])
def backend(request, monkeypatch):
    if request.param == "source":
        monkeypatch.setattr(codec, "_native", None)
    elif codec._native is None:
        pytest.skip("eva_text_rs voice codec not built")
    return codec._native


def _frame(value):
    return f"<realtime_delegation><input>{value}</input></realtime_delegation>"


@pytest.mark.parametrize("content", [
    "  Een vraag?  ",
    [{"text": ""}, {"text": " Hallo "}, {"transcript": "wereld"}],
    [{"text": _frame("Eerder")}, {"text": _frame("Hé &amp; 🎤")}, {"text": "irrelevant"}],
    _frame("Een <nested/> vraag"),
    "<realtime_delegation>",
    "<realtime_delegation><source> transcript_tail_flush </source></realtime_delegation>",
    "🎤" * 4095,
    "🌲" * 5000,
    [],
    None,
])
def test_last_turn_with_bounded_history(backend, content):
    body = {"input": [
        {"role": "user", "content": "outside history"},
        {"role": "assistant", "content": "earlier"},
        {"role": "user", "content": "🧡" * 280},
        {"role": "assistant", "content": 'Spreek exact uit: "één"'},
        {"role": "user", "content": _frame("hidden")},
        {"role": "assistant", "content": "Spreek exact uit: invalid"},
        {"role": "assistant", "content": "laatste"},
        {"role": "system", "content": "ignored"},
        {"role": "user", "content": content},
        *[{"role": "assistant", "content": "not yet"} for _ in range(10)],
    ]}
    raw = json.dumps(body).encode()
    if backend is not None:
        assert backend.voice_request(raw, codec._unframe) is not None
    text, framed = codec.request(raw)
    expected, expected_frame = codec.delegation_request(body)
    assert (text, framed) == (expected, expected_frame)
    assert isinstance(text, Superseded) == isinstance(expected, Superseded)
    assert "outside history" not in text and "not yet" not in text
    assert len(text) <= 4096


@pytest.mark.parametrize("reply", ["", "Ja.", 'Nee, "zo". 🎵\n\t\\\x00', "😀" * 12000])
def test_sse_exact_bytes(backend, reply, monkeypatch):
    request = 'test-\n-"🌷'
    stream = codec.created(request) + codec.completion(reply, request, start_seq=17)
    monkeypatch.setattr(codec, "_native", None)
    assert stream == codec.created(request) + codec.completion(reply, request, start_seq=17)
    assert (b"response.output_text.delta" in stream) is bool(reply)


def test_nonstandard_and_invalid_envelopes(backend):
    assert codec.request(b'{"input":[{"role":"user","content":[{"text":123}]}]}') == ("123", False)
    assert codec.request(b'{"input":[{"role":"user","content":"\xff"}]}') == ("\ufffd", False)
    assert codec.request(b'{"input":[],"input":[{"role":"user","content":"last"}]}') == ("last", False)
    with pytest.raises(json.JSONDecodeError):
        codec.request(b'{"input":[')


def test_audio_and_tool_metadata_are_not_deserialized_into_python(monkeypatch):
    if codec._native is None:
        pytest.skip("eva_text_rs voice codec not built")
    raw = json.dumps({"tools": [{"metadata": "x" * 250000}], "input": [
        {"role": "user", "content": [{"audio": "x" * 1200000}, {"transcript": "Hallo Eva"}]},
    ]}).encode()
    monkeypatch.setattr(codec.json, "loads", lambda *_: pytest.fail("unexpected source fallback"))
    assert codec.request(raw) == ("Hallo Eva", False)
