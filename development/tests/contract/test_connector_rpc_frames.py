"""Frame boundaries stay identical for standalone workers and the runtime."""

import json
from pathlib import Path

import pytest

from eva.contracts import connector_rpc as rpc


@pytest.fixture(scope="module")
def replies():
    corpus = Path(__file__).resolve().parents[3] / "deploy/schemas/contracts/contract-corpus-v1.json"
    by_id = {item["caseId"]: item for item in json.loads(corpus.read_bytes())["cases"]}
    return tuple(
        model.model_validate(json.loads(by_id[f"valid-connector-{name}-success"]["wireUtf8"]))
        for name, model in (
            ("initialize", rpc.ConnectorInitializeSuccess),
            ("invoke", rpc.ConnectorInvokeSuccess),
        )
    )


def frame(body):
    return b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body


@pytest.mark.parametrize("native", [False, True])
def test_decode_same_exchange_in_place(replies, monkeypatch, native):
    first, second = [frame(rpc.canonical_json_bytes(msg.model_dump(mode="json"))) for msg in replies]
    if native:
        if rpc._NATIVE_DECODE is None or rpc._NATIVE_ENCODE is None:
            pytest.skip("standalone installation")

        def unexpected_reference_call(*args, **kwargs):
            pytest.fail("valid RPC frame fell back to the Python reference")

        monkeypatch.setattr(rpc, "require_canonical_bytes", unexpected_reference_call)
        monkeypatch.setattr(rpc, "canonical_json_bytes", unexpected_reference_call)
    else:
        monkeypatch.setattr(rpc, "_NATIVE_DECODE", None)
        monkeypatch.setattr(rpc, "_NATIVE_ENCODE", None)
    stream = first + second
    assert b"".join(map(rpc.encode_connector_rpc_frame, replies)) == stream
    assert rpc.decode_connector_rpc_exchange(stream) == replies
    assert rpc.decode_connector_rpc_frame_prefix(stream) == (replies[0], second)
    assert rpc.decode_connector_rpc_frame_at(stream, len(first)) == (replies[1], len(stream))


@pytest.mark.parametrize("bad", [
    b"Content-Length: 1",
    b"Content-Length: 01\r\n\r\n{}",
    b"Content-Length: 1048577\r\n\r\n",
    b"Content-Length: 2\r\n\r\n{",
    b"Content-Length: 2\r\nX: 3\r\n\r\n{}",
    frame(b'{"a":1,"a":2}'),
    frame(b'{"contract": "unknown"}'),
    frame(b'{"contract":"unknown"}'),
    frame(b'{"a":1.5}'),
])
def test_malformed_second_frame_keeps_reference_diagnostic(bad, monkeypatch):
    stream = b"prefix" + bad
    with pytest.raises(ValueError) as default:
        rpc.decode_connector_rpc_frame_at(stream, 6)
    monkeypatch.setattr(rpc, "_NATIVE_DECODE", None)
    with pytest.raises(ValueError) as reference:
        rpc.decode_connector_rpc_frame_at(stream, 6)
    assert type(default.value) is type(reference.value)
    assert str(default.value) == str(reference.value)


@pytest.mark.parametrize("offset", [-1, True, 3])
def test_invalid_frame_offset(offset):
    with pytest.raises(ValueError, match="invalid connector frame offset"):
        rpc.decode_connector_rpc_frame_at(b"{}", offset)
