from __future__ import annotations

import json
from typing import Any

import pytest

from eva.contracts.base import (
    JSON_SAFE_INTEGER_MAX,
    MAX_CONTRACT_BYTES,
    MAX_NESTING_DEPTH,
    ContractModel,
)
from eva.contracts.canonical_json import canonical_json_bytes

native = pytest.importorskip("eva_text_rs")
pytestmark = pytest.mark.skipif(
    not hasattr(native, "encode_validated"), reason="older optional native extension"
)


class Envelope(ContractModel):
    message: str


@pytest.mark.parametrize(
    "value",
    [
        None,
        False,
        True,
        0,
        -JSON_SAFE_INTEGER_MAX,
        JSON_SAFE_INTEGER_MAX,
        [],
        {},
        [{"nested": [{}]}, "✈️"],
        {"\U00010000": "😀", "\ue000": 12, "a": True, "é": None, "A": -1},
        {'/"\\': "".join(map(chr, range(1, 32))) + "\u2028\u2029\u007f"},
    ],
)
def test_exact_bytes_and_count(value: Any) -> None:
    wire = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    assert (
        native.encode_validated(value, len(wire), 64)
        == canonical_json_bytes(value)
        == wire
    )
    assert native.model_fits(value, len(wire), 64)
    assert native.encode_validated(value, len(wire) - 1, 64) is None
    assert not native.model_fits(value, len(wire) - 1, 64)


def test_contract_size_counts_escaped_and_multibyte_text() -> None:
    count = MAX_CONTRACT_BYTES - len(b'{"message":""}')
    text = "😀\n" * (count // 6) + "x" * (count % 6)
    assert len(canonical_json_bytes(Envelope(message=text))) == MAX_CONTRACT_BYTES
    with pytest.raises(ValueError, match="contract exceeds"):
        Envelope(message=text + "x")
    with pytest.raises(ValueError, match="canonical payload exceeds"):
        canonical_json_bytes({"message": text + "x"})


def test_depth_and_unsupported_shapes_fall_back_without_partial_output() -> None:
    class SpecialInt(int):
        pass

    value: Any = 1
    for _ in range(MAX_NESTING_DEPTH):
        value = [value]
    assert native.encode_validated(value, 1024, 64) == canonical_json_bytes(value)
    for unsupported in ([value], [SpecialInt(1)], [1.5], {2: 3}, 2**80, "\ud800"):
        assert native.encode_validated(unsupported, 1024, 64) is None
        assert not native.model_fits(unsupported, 1024, 64)
    assert canonical_json_bytes([SpecialInt(1)]) == b"[1]"


@pytest.mark.parametrize("invalid", [1.25, JSON_SAFE_INTEGER_MAX + 1, "\0", "e\u0301"])
def test_public_encoder_still_validates(invalid: Any) -> None:
    with pytest.raises(ValueError):
        canonical_json_bytes({"key": invalid})


def test_forbidden_scalars_across_all_unicode_planes() -> None:
    for point in (
        0,
        0xD800,
        0xDFFF,
        *range(0xFDD0, 0xFDF0),
        *((plane << 16) | end for plane in range(17) for end in (65534, 65535)),
    ):
        text = "é" + chr(point)
        assert not native.permitted_scalars(text)
        with pytest.raises(ValueError):
            canonical_json_bytes(text)
    assert native.permitted_scalars("é" + chr(0x10FFFD))


@pytest.mark.parametrize("bad", [
    {"nested": [0, "e\u0301"]}, {"bad\x00key": True}, [0] * 1025,
    {str(i): None for i in range(1025)}, {"x": JSON_SAFE_INTEGER_MAX + 1},
])
def test_native_traversal_never_returns_invalid_bytes_or_size(bad):
    assert not native.valid_json_tree(bad)
    assert native.encode_validated(bad, MAX_CONTRACT_BYTES, 64) is None
    assert native.validated_size(bad, MAX_CONTRACT_BYTES, 64) is None
    with pytest.raises(ValueError):
        canonical_json_bytes(bad)
