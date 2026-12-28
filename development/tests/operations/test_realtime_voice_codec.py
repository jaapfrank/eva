"""Wire contract for the native realtime bridge, including nonstandard requests."""

from hashlib import sha256
import json
from types import MappingProxyType

import pytest

from eva.operations import appliance_realtime_voice as voice
from eva.operations import realtime_voice_codec as codec
from eva.operations.spoken_continuation import Superseded


def _frame(value):
    return f"<realtime_delegation><input>{value}</input></realtime_delegation>"


_HISTORY = (
    "\n[Eerder in dit lopende spraakgesprek: Eva: earlier | Gebruiker: "
    + "🧡" * 260 + " | Eva: één | Eva: laatste]"
)


@pytest.mark.parametrize(("content", "expected", "framed"), [
    ("  Een vraag?  ", "Een vraag?" + _HISTORY, False),
    ([{"text": ""}, {"text": " Hallo "}, {"transcript": "wereld"}], "Hallo wereld" + _HISTORY, False),
    ([{"text": _frame("Eerder")}, {"text": _frame("Hé &amp; 🎤")}, {"text": "irrelevant"}],
     "Hé & 🎤" + _HISTORY, True),
    (_frame("Een <nested/> vraag"), "Een" + _HISTORY, True),
    ("<realtime_delegation>", "", True),
    ("<realtime_delegation><source> transcript_tail_flush </source></realtime_delegation>",
     Superseded(), True),
    ("🎤" * 4095, "🎤" * 4095 + "\n", False),
    ("🌲" * 5000, "🌲" * 4096, False),
    ([], "", False),
    (None, "", False),
])
def test_last_turn_with_bounded_history(content, expected, framed):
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
    assert codec.require_native().voice_request(raw, codec._unframe) is not None
    for result in (codec.request(raw), codec.delegation_request(MappingProxyType(body))):
        assert result == (expected, framed)
        assert isinstance(result[0], Superseded) == isinstance(expected, Superseded)


# Captured from the previous source encoder, including whitespace, UTF-8 and escapes.
@pytest.mark.parametrize(("reply", "digest"), [
    ("", "aba88ace9b0f6213c1a4ed79ada054edefdee92070894b26323b6135c72ad8ff"),
    ("Ja.", "5326e1897dea0a5e032f6e0195def6dd8aedca2be39f2fb99e6c1790dbf4019b"),
    ('Nee, "zo". 🎵\n\t\\\x00', "d4606463cc368f46e36be52a309dba7c9ebccdacae7e3567463fea05907b57cf"),
    ("😀" * 12000, "a0229120c1439ccb2aaa26f7245c01e9bcbf07c0d27a0f40c97611cb9a539816"),
])
def test_sse_exact_bytes(reply, digest):
    request = 'test-\n-"🌷'
    stream = codec.created(request) + codec.completion(reply, request, start_seq=17)
    assert sha256(stream).hexdigest() == digest
    assert (b"response.output_text.delta" in stream) is bool(reply)


def test_native_sequence_numbers_never_wrap():
    maximum = 2**63 - 1
    assert str(maximum).encode() in codec.completion("", "test", start_seq=maximum)
    assert str(maximum).encode() in codec.completion("reply", "test", start_seq=maximum - 5)
    with pytest.raises(OverflowError):
        codec.completion("reply", "test", start_seq=maximum - 4)


def test_nonstandard_and_invalid_envelopes():
    assert codec.request(b'{"input":[{"role":"user","content":[{"text":123}]}]}') == ("123", False)
    assert codec.request(b'{"input":[{"role":"user","content":"\xff"}]}') == ("\ufffd", False)
    assert codec.request(b'{"input":[],"input":[{"role":"user","content":"last"}]}') == ("last", False)
    assert codec.request(b'{"input":[{"role":"user","content":[{"text":0,"transcript":true}]}]}') == ("True", False)
    nested = {"input": [{"role": "user", "content": [{"text": {"text": 1}}]}]}
    assert codec.delegation_request(nested) == ("{'text': 1}", False)
    for raw in (b'null', b'[]', b'{}', b'{"input":"not a list"}'):
        assert codec.request(raw) == ("", False)
    with pytest.raises(json.JSONDecodeError):
        codec.request(b'{"input":[')


def test_audio_and_tool_metadata_are_not_deserialized_into_python(monkeypatch):
    raw = json.dumps({"tools": [{"metadata": "x" * 250000}], "input": [
        {"role": "user", "content": [{"audio": "x" * 1200000}, {"transcript": "Hallo Eva"}]},
    ]}).encode()
    monkeypatch.setattr(codec.json, "loads", lambda *_: pytest.fail("unexpected JSON normalization"))
    assert codec.request(raw) == ("Hallo Eva", False)


def test_missing_extension_prevents_dispatch_and_listener_start(monkeypatch):
    monkeypatch.setattr(codec, "_native", None)
    bridge = voice._LoopbackEvaVoiceBridge(lambda _: pytest.fail("unexpected dispatch"))
    for action in (bridge.ensure_started, lambda: codec.request(b"{}"),
                   lambda: codec.delegation_request({}), lambda: codec.created("id"),
                   lambda: codec.completion("reply", "id")):
        with pytest.raises(RuntimeError, match="eva_text_rs"):
            action()
    assert bridge._server is None
