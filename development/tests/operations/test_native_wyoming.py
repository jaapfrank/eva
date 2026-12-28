"""Wyoming transport parity on isolated loopback; no STT, microphone or accounts."""
from __future__ import annotations

import asyncio
import errno
import json
import random
import socket
import struct
import threading
from unittest.mock import Mock, patch

import pytest

from eva.operations import native_rust_bridge as bridge
from eva.operations import wyoming_voice_pe as wy

encode = wy.encode_wyoming_event


def reply(stream):
    header = json.loads(stream.readline())
    return header["type"], json.loads(stream.read(header["data_length"]))


def decoder():
    stream = bridge.open_native_wyoming()
    if stream is None:
        pytest.skip("Build eva-native-rs for the Wyoming ABI tests")
    return stream


@pytest.fixture(params=["rust", "python"])
def listener(request, monkeypatch):
    native = request.param == "rust"
    if native:
        decoder().close()
    else:
        monkeypatch.setattr(bridge, "get_native_rust_lib", lambda: None)
    service = Mock()
    service.client_permitted.return_value = True
    service.transcribe_voice_pe_pcm16.return_value = {"text": " Dít is één test. "}
    server = wy.WyomingVoicePeServer(service, host="127.0.0.1", port=0)
    port = server.start_background()
    assert port > 0
    try:
        yield ("127.0.0.1", port), service
    finally:
        server.stop()


def test_loopback_fragmented_headers_multibyte_data_and_pipelined_turns(listener):
    address, service = listener
    data = b'{"language":"nl-BE"}'
    first = b'{"type":"asr-start","data":{"language":"en"},"data_length":20}\n' + data
    pcm = struct.pack("<6h", -1001, 1000, 0, 0, 1, 1)
    events = [
        encode("describe"), first, encode("audio-start", {"rate": 48000, "channels": 2}),
        encode("audio-chunk", payload=pcm[:3]), encode("audio-chunk", payload=pcm[3:]),
        encode("audio-stop"), encode("audio-stop"),
        encode("extension", {"name": "é"}, encode("audio-stop")),
        encode("audio-chunk", payload=b"\x99\x88\x77"),
        encode("transcribe"), encode("audio-chunk", payload=b"\x12\x34\x56"), encode("audio-stop"),
    ]
    with socket.create_connection(address, timeout=3) as sock, sock.makefile("rb") as stream:
        raw = b"".join(events)
        for offset in range(0, len(raw), 17):
            sock.sendall(raw[offset:offset+17])
        assert reply(stream) == ("info", wy.build_wyoming_info_payload())
        assert reply(stream) == ("transcript", {"text": "Dít is één test."})
        assert reply(stream) == ("transcript", {"text": ""})
        assert reply(stream) == ("transcript", {"text": "Dít is één test."})
    calls = service.transcribe_voice_pe_pcm16.call_args_list
    assert [c.args for c in calls] == [(b"\xff\xff",), (b"\x12\x34",)]
    assert [c.kwargs for c in calls] == [
        dict(sample_rate=16000, width=2, channels=1, language=lang) for lang in ("nl-BE", "nl")
    ]


def test_stereo_lasts_longer_than_old_byte_limit(listener):
    address, service = listener
    frame = struct.pack("<hh", 77, 123)
    packet = encode("audio-chunk", {"rate": 48000, "channels": 2}, frame * (8 * 48000))
    with socket.create_connection(address, timeout=4) as sock, sock.makefile("rb") as stream:
        sock.sendall(packet + encode("audio-stop"))
        assert reply(stream)[0] == "transcript"
    assert service.transcribe_voice_pe_pcm16.call_args.args[0] == struct.pack("<h", 100) * (8 * 16000)


def _expect_rejection(sock):
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError as exc:
        # The listener may already have rejected the header and closed the socket.
        if exc.errno != errno.ENOTCONN:
            raise
    assert sock.recv(1) == b""


def test_rejection_still_requires_eof_when_peer_closed_first():
    sock = Mock()
    sock.shutdown.side_effect = OSError(errno.ENOTCONN, "already disconnected")
    sock.recv.return_value = b""
    _expect_rejection(sock)
    sock.recv.return_value = b"!"
    with pytest.raises(AssertionError):
        _expect_rejection(sock)
    sock.shutdown.side_effect = OSError(errno.EINVAL, "invalid argument")
    with pytest.raises(OSError) as exc:
        _expect_rejection(sock)
    assert exc.value.errno == errno.EINVAL


def test_incomplete_bad_and_disallowed_streams_are_never_transcribed(listener):
    address, service = listener
    for invalid in (
        b'{"type":"audio-chunk","payload_length":10}\n\x00',
        b'{"type":"audio-chunk","payload_length":-1}\n',
        b'{"type":"audio-chunk","payload_length":4194305}\n',
        b'{"type":"audio-start","data_length":262145}\n',
        b'{"type":"audio-chunk","payload_length":true}\n',
        b'{"type":"describe","type":"audio-stop"}\n',
        b'{"type":"audio-start","data":{"rate":null}}\n',
        b'{"type":"audio-chunk","data":{"rate":1}}\n',
        encode("audio-start", {"width": 3}), encode("audio-start", {"channels": 9}),
        encode("audio-chunk", payload=b"12") + encode("audio-chunk", {"rate": 8000}, b"34"),
        encode("audio-chunk", payload=b"x" * 1_440_001), b"x" * 65537,
    ):
        with socket.create_connection(address, timeout=3) as sock:
            try:
                sock.sendall(invalid)
                _expect_rejection(sock)
            except (BrokenPipeError, ConnectionResetError):
                pass
    service.client_permitted.return_value = False
    with socket.create_connection(address, timeout=3) as sock:
        try:
            sock.sendall(encode("audio-chunk", payload=b"12") + encode("audio-stop"))
            assert sock.recv(1) == b""
        except (BrokenPipeError, ConnectionResetError):
            pass
    service.transcribe_voice_pe_pcm16.assert_not_called()


def test_incremental_parser_matches_batch_pcm_on_arbitrary_splits():
    rng = random.Random(558)
    stream = decoder()
    try:
        for rate in (8000, 11025, 16000, 44100, 48000, 192000):
            for width in (1, 2, 4):
                for channels in (1, 2, 8):
                    fmt = {"rate": rate, "width": width, "channels": channels}
                    pcm = rng.randbytes(4609)
                    chunks = [encode("audio-chunk", payload=pcm[i:i+101]) for i in range(0, len(pcm), 101)]
                    wire = encode("audio-start", fmt) + b"".join(chunks) + encode("audio-stop")
                    code = 0
                    while wire:
                        used, code, result, language = stream.feed(wire[:rng.randint(1, 241)])
                        wire = wire[used:]
                    assert code == 2 and language == "nl"
                    options = dict(sample_rate=rate, width=width, channels=channels)
                    assert result == wy.normalize_pcm_to_16k_mono_s16le(pcm, **options)
                    with patch.object(bridge, "get_native_rust_lib", return_value=None):
                        assert result == wy.normalize_pcm_to_16k_mono_s16le(pcm, **options)
    finally:
        stream.close()
        stream.close()
    with pytest.raises(ValueError):
        stream.feed(encode("describe"))


def test_exact_duration_limit_and_no_decoder_recovery_after_invalid_input():
    stream = decoder()
    try:
        frame = encode("audio-chunk", payload=b"x" * 32000)
        for _ in range(45):
            stream.feed(frame)
        assert stream.feed(encode("audio-stop"))[2] == b"x" * 1_440_000
        for _ in range(45):
            stream.feed(frame)
        with pytest.raises(ValueError):
            stream.feed(encode("audio-chunk", payload=b"x"))
        with pytest.raises(ValueError):
            stream.feed(encode("audio-stop"))
    finally:
        stream.close()


@pytest.mark.parametrize("response,expected", [
    (encode("notice", payload=b"ignored") + encode("transcript", {"text": "  Dág  "}), "Dág"),
    (b'{"type":"transcript","data_length":-1}\n', None),
    (b'{"type":"transcript","payload_length":999999999}\n', None),
    (b'{"type":"transcript","data_length":14}\n{}', None),
])
def test_upstream_decoder_checks_both_declared_lengths(response, expected):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)
        def upstream():
            with listener.accept()[0] as sock, sock.makefile("rb") as stream:
                for kind in ("transcribe", "audio-start", "audio-chunk", "audio-stop"):
                    header = json.loads(stream.readline())
                    assert header["type"] == kind
                    stream.read(header.get("data_length", 0) + header.get("payload_length", 0))
                sock.sendall(response)

        server = threading.Thread(target=upstream)
        server.start()
        try:
            host, port = listener.getsockname()
            assert wy.query_upstream_wyoming_asr(host, port, b"1234", timeout_s=2) == expected
        finally:
            server.join(timeout=3)


def test_legacy_library_fallback_and_invalid_rate_before_allocation(monkeypatch):
    monkeypatch.setattr(bridge, "get_native_rust_lib", lambda: object())
    assert bridge.open_native_wyoming() is None
    with pytest.raises(ValueError):
        wy.normalize_pcm_to_16k_mono_s16le(b"x" * 4096, sample_rate=1)

    async def incomplete():
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"type":"audio-stop"}')
        reader.feed_eof()
        await wy.read_wyoming_event(reader)
    with pytest.raises(ValueError):
        asyncio.run(incomplete())


def _metadata(kind, inline, extra, payload=b""):
    body = json.dumps(extra).encode()
    header = dict(type=kind, data=inline, data_length=len(body), payload_length=len(payload))
    return json.dumps(header).encode() + b"\n" + body + payload


@pytest.mark.parametrize("extra,expected", [({}, "en"), ({"language": None}, "nl"), ({"language": "nl-BE"}, "nl-BE")])
def test_language_override_and_unrelated_extension_metadata(listener, extra, expected):
    address, service = listener
    wire = (
        _metadata("transcribe", {"language": "en", "rate": ["not audio"]}, extra)
        + _metadata("extension", {"channels": ["a"]}, {"rate": {}, "language": False}, b"\n{}")
        + _metadata("audio-chunk", {"language": ["irrelevant"]}, {}, b"\x01\x02")
        + encode("audio-stop")
    )
    with socket.create_connection(address, timeout=3) as sock, sock.makefile("rb") as stream:
        sock.sendall(wire)
        assert reply(stream)[0] == "transcript"
    service.transcribe_voice_pe_pcm16.assert_called_once_with(
        b"\x01\x02", sample_rate=16000, width=2, channels=1, language=expected,
    )


@pytest.mark.parametrize("key", ["rate", "width", "channels"])
@pytest.mark.parametrize("kind", ["audio-start", "audio-chunk"])
def test_format_omitted_inherited_overridden_and_null(key, kind):
    fmt = {"rate": 8000, "width": 1, "channels": 2}
    pcm = bytes([129, 128, 127, 128])
    expected = struct.pack("<4h", 256, 256, -256, -256)
    prefix = encode("audio-start", fmt) if kind == "audio-chunk" else b""

    async def consume(wire, native):
        reader = asyncio.StreamReader()
        reader.feed_data(wire)
        reader.feed_eof()
        stream = decoder() if native else None
        try:
            requests = wy._native_requests(reader, stream) if stream else wy._reference_requests(reader)
            return [r async for r in requests]
        finally:
            if stream:
                stream.close()

    for inline, extra, valid in (
        (fmt, {}, True),
        ({**fmt, key: None}, {key: fmt[key]}, True),
        ({**fmt, key: None}, {}, False),
        (fmt, {key: None}, False),
        ({}, {}, True),
    ):
        wire = prefix + _metadata(kind, inline, extra) + encode("audio-chunk", payload=pcm) + encode("audio-stop")
        for native in (False, True):
            if valid:
                audio = pcm if kind == "audio-start" and not inline else expected
                assert asyncio.run(consume(wire, native)) == [(audio, "nl")]
            else:
                with pytest.raises(ValueError):
                    asyncio.run(consume(wire, native))


@pytest.mark.parametrize("kind,key,raw", [
    ("audio-start", "rate", "16000"), ("audio-chunk", "width", "2"),
    ("audio-start", "channels", "1"), ("transcribe", "language", '"en"'),
])
def test_object_cannot_represent_a_scalar_field(listener, kind, key, raw):
    address, service = listener
    wire = (_metadata(kind, {key: {"$serde_json::private::RawValue": raw}}, {})
            + encode("audio-chunk", payload=b"xx") + encode("audio-stop"))
    with socket.create_connection(address, timeout=3) as sock:
        sock.sendall(wire)
        _expect_rejection(sock)
    service.transcribe_voice_pe_pcm16.assert_not_called()
