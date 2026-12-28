"""Parity for the native EvaCanonicalJSON/v1 reader and its fallback."""

from __future__ import annotations

import json
import unicodedata
from typing import Any

import pytest

from eva.contracts import canonical_json as wire

native = pytest.importorskip("eva_text_rs")
pytestmark = pytest.mark.skipif(
    not hasattr(native, "decode_contract"), reason="older optional text extension"
)


def read(data: bytes) -> dict[str, Any] | None:
    return native.decode_contract(
        data,
        unicodedata.is_normalized,
        wire.MAX_NESTING_DEPTH,
        wire.MAX_COLLECTION_ITEMS,
        wire.JSON_SAFE_INTEGER_MAX,
    )


@pytest.mark.parametrize(
    "data",
    [
        b"{}",
        b' {"z": [{"n":null},true,false,[]], "a":-9007199254740991}\r\n',
        b'{"a": 9007199254740991, "b":"\\ud83c\\udf0d","\\u03c0":1}',
        b'{"a":[' + b"0," * 1023 + b"0]}",
        b'{"a":' + b"[" * 64 + b"]" * 64 + b"}",
        '{"☕":"café","語言":"漢字","esc":"\\n\\t\\""}'.encode(),
        json.dumps({str(i): i for i in range(1024)}).encode(),
    ],
)
def test_valid_objects_preserve_wire_order_and_type(
    data: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = json.loads(data)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("reference decoder called for supported input")

    monkeypatch.setattr(json, "loads", unexpected)
    assert repr(read(data)) == repr(expected)
    assert repr(wire.decode_json_bytes(data)) == repr(expected)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"[]",
        b"null",
        b"{}{}",
        b'{"x":0} x',
        b'{"x":"\xff"}',
        b"\xef\xbb\xbf{}",
        b'{"n": 9007199254740992}',
        b'{"n":-9007199254740992}',
        b'{"x":true,}',
        b'{"n":1.0}',
        b'{"n":-0.00}',
        b'{"n":1e4}',
        b'{"n":NaN}',
        b'{"n":Infinity}',
        b'{"nul":"\\u0000"}',
        b'{"\\u0000":0}',
        b'{"x":"\\ud800"}',
        b'{"x":"\\uffff"}',
        b'{"x":"e\\u0301"}',
        b'{"e\\u0301":true}',
        b'{"x":{"\\u0061":1,"a":2}}',
        b'{"a":[' + b"0," * 1024 + b"0]}",
        b'{"x":' + b"[" * 64 + b"0" + b"]" * 64 + b"}",
        json.dumps({str(i): i for i in range(1025)}).encode(),
    ],
)
def test_invalid_values_retain_reference_errors(
    data: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert read(data) is None
    with pytest.raises(ValueError) as actual:
        wire.decode_json_bytes(data)
    monkeypatch.setattr(wire, "_NATIVE_READER", None)
    with pytest.raises(ValueError) as reference:
        wire.decode_json_bytes(data)
    assert type(actual.value) is type(reference.value)
    assert str(actual.value) == str(reference.value)


def test_size_and_canonicality_are_still_enforced() -> None:
    data = b'{"a":-0}'
    assert wire.decode_json_bytes(data, maximum_bytes=len(data)) == {"a": 0}
    with pytest.raises(ValueError, match="exceeds"):
        wire.decode_json_bytes(data, maximum_bytes=len(data) - 1)
    with pytest.raises(ValueError, match="not EvaCanonicalJSON"):
        wire.require_canonical_bytes(data)


def test_repeated_keys_are_scoped_to_the_current_object() -> None:
    data = b'{"items":[{"long_key":0},{"long_key":1},{"long_key":2}]}'
    result = read(data)
    assert result is not None
    rows = result["items"]
    assert rows == [{"long_key": v} for v in range(3)]
    assert next(iter(rows[0])) is next(iter(rows[1]))
    assert read(b'{"items":[{"long_key":1,"long_key":2}]}') is None
