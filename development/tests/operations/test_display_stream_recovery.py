"""No household data, microphone, network or real reader."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from eva.operations import display_stream as ds
from eva.operations.voice_core_session import CoreTurns
from eva.voice_service.display_reader import verified


def test_regular_handoff_replaces_the_speculative_deadline(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 10.0)
    monkeypatch.setattr(ds, "time", clock)
    monkeypatch.setattr(ds, "require_live_microphone", lambda *_: None)
    turns = CoreTurns()
    turns.server_audio = True
    reader = turns.reader = ds._Output()
    reader.offer_until = 11
    ds.prepare(None, None, turns, "now", speculative=True, preview="Acht.")
    assert reader.submitted.is_set()
    clock.monotonic = lambda: 12.0
    reader.check(None, None, turns)
    assert not reader.expired() and not reader.stop.is_set()


@pytest.mark.parametrize("reason", ["silent", "partial", "twice", "new", "guest", "cancelled"])
def test_failed_reader_can_retry_only_before_the_first_packet(monkeypatch, reason):
    from eva.operations import wall_dashboard

    service = SimpleNamespace(_load_state=lambda: {})
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: False)
    turns = CoreTurns()
    turns.admit("now")
    initial = turns.reader = ds._Output()
    initial.packets.put("bXAz")
    calls = []

    def reserve(*args, **kwargs):
        if not calls:
            calls.append(initial)
            return initial
        fresh = turns.reader = ds._Output()
        calls.append(fresh)
        if reason == "twice":
            fresh.failed = True
            fresh.stop.set()
        fresh.packets.put("bXAz")
        fresh.packets.put(None)
        return fresh

    monkeypatch.setattr(ds, "_reserve", reserve)
    answer = ds.response(service, None, turns, "now", "Proef.", lambda: None, lambda: reason != "guest")

    async def consume():
        def decode(chunk):
            assert isinstance(chunk, str)
            return json.loads(chunk)

        packets = []
        it = aiter(answer.body_iterator)
        if reason == "partial":
            packets.append(decode(await anext(it)))
        if reason == "new":
            turns.admit("next")
        initial.failed = reason != "cancelled"
        initial.stop.set()
        return packets + [decode(chunk) async for chunk in it]

    packets = asyncio.run(consume())
    assert len(calls) == (2 if reason in ("silent", "twice") else 1)
    if reason == "silent":
        assert calls[-1].claimed and calls[-1].text == "Proef."
        assert packets == [{"turn_id": "now", "mp3": "bXAz"}, {"turn_id": "now", "done": True}]
    else:
        assert len(packets) == int(reason == "partial")
        assert turns.last_clip is None


@pytest.mark.parametrize("echo", ["De ‘proef’ op 8 mei.", "De 'proef' op 8 mei.", "De 'proef' op 9 mei."])
def test_typographic_quotes_are_equivalent_but_changed_words_are_not(echo):
    channel = SimpleNamespace(send=lambda _: None)

    async def check():
        messages = asyncio.Queue()
        turn = {"id": "test", "role": "assistant"}
        for event in ({"type": "turn.created", "turn": turn},
                      {"type": "output_transcript.added", "delta": echo},
                      {"type": "turn.done", "turn": {**turn, "transcript": echo}}):
            messages.put_nowait(json.dumps(event))
        await verified(channel, messages, "De ‘proef’ op 8 mei.", asyncio.Event())

    if "9" in echo:
        with pytest.raises(ValueError, match="mismatch"):
            asyncio.run(check())
    else:
        asyncio.run(check())


@pytest.mark.parametrize("fragments, final, ok", [
    (["De accu is ", "64", " %", " vol."], "De accu is 64 % vol.", True),
    (["De accu is 64", "\u202f% vol."], "De accu is 64% vol.", True),
    (["De accu is 64% vol."], "De accu is 46% vol.", False),
    (["De accu is 64 %", " leeg."], "De accu is 64% vol.", False),
    (["De accu is 64 %"], "De accu is 64% vol.", False),
    (["De accu is 64 vol."], "De accu is 64% vol.", False),
])
def test_percent_spacing_during_playback_still_requires_both_transcripts(fragments, final, ok):
    async def playback():
        messages = asyncio.Queue()
        started = asyncio.Event()
        turn = {"id": "test", "role": "assistant"}
        for event in ({"type": "turn.created", "turn": turn},
                      *({"type": "output_transcript.added", "delta": part} for part in fragments),
                      {"type": "turn.done", "turn": {**turn, "transcript": final}}):
            messages.put_nowait(json.dumps(event))
        await verified(SimpleNamespace(send=lambda _: None), messages, "De accu is 64% vol.", started)
        assert started.is_set()

    if ok:
        asyncio.run(playback())
    else:
        with pytest.raises(ValueError, match="mismatch"):
            asyncio.run(playback())


@pytest.mark.parametrize("timing", [b"!timing 40 310", b"!timing 400 12", b"!timing invalid",
                                  b"!timing 3 2\n!timing 3 2", b"YQ==\n!timing 2 3"])
def test_packet_metrics_do_not_open_or_bypass_the_audio_gate(capsys, timing):
    import os

    output = ds._Output()
    read, write = os.pipe()
    with os.fdopen(read, "rb") as source:
        with os.fdopen(write, "wb") as target:
            target.write(timing + b"\nYg==\ndone\n")
        if timing in (b"!timing 40 310", b"!timing 400 12"):
            output._read(SimpleNamespace(stdout=source), lambda: None)
            assert output.packets.get_nowait() == "Yg==" and output.packets.get_nowait() is None
            _, audio, prefix = timing.decode().split()
            assert f"audio_ms={audio} prefix_ms={prefix}" in capsys.readouterr().out
        else:
            with pytest.raises(ValueError):
                output._read(SimpleNamespace(stdout=source), lambda: None)
            assert "Yg==" not in output.packets.queue


@pytest.mark.parametrize(("script", "fragments"), [
    ("De deur is gesloten.", ["Spreek exact uit:"]),
    ("Spreek zachter.", ["Spreek", " exact", " uit:"]),
])
def test_spoken_instruction_cannot_open_the_audio_gate(script, fragments):
    async def check():
        matched = asyncio.Event()
        messages = asyncio.Queue()
        for fragment in fragments:
            messages.put_nowait(json.dumps({"type": "output_transcript.added", "delta": fragment}))
        with pytest.raises(ValueError, match="mismatch"):
            await verified(SimpleNamespace(send=lambda _: None), messages, script, matched)
        assert not matched.is_set()

    asyncio.run(check())


def test_native_script_preserves_words_and_punctuation_across_packets():
    from eva.voice_service.pcm import _native

    guard = _native().DisplayTranscript("Café ‘Test’ 42% vol.", "Spreek exact uit")
    assert guard.push("Cafe\u0301 'Test' 4")
    assert guard.push("2 % vol")
    assert guard.complete("Café ‘Test’ 42% vol!")
    assert not guard.complete("Café Test 42% vol!")
    assert not guard.complete("Café ‘Test’ 42,1% vol!")
    assert guard.push(" extra") is None
    with pytest.raises(ValueError):
        _native().DisplayTranscript("…", "Spreek exact uit")


def test_short_script_matching_instruction_prefix_is_released_only_at_completion():
    async def check():
        matched = asyncio.Event()
        messages = asyncio.Queue()
        turn = {"id": "test", "role": "assistant", "transcript": "Spreek."}
        messages.put_nowait(json.dumps({"type": "turn.created", "turn": turn}))
        messages.put_nowait(json.dumps({"type": "output_transcript.added", "delta": "Spreek."}))
        verifying = asyncio.create_task(verified(SimpleNamespace(send=lambda _: None), messages, "Spreek.", matched))
        await asyncio.sleep(0)
        assert messages.empty() and not matched.is_set()
        messages.put_nowait(json.dumps({"type": "turn.done", "turn": turn}))
        await verifying
        assert matched.is_set()

    asyncio.run(check())


def test_error_packet_never_releases_later_audio_or_private_text(capsys):
    import os
    from contextlib import closing

    output = ds._Output()
    read, write = os.pipe()
    with closing(os.fdopen(read, "rb")) as source:
        with os.fdopen(write, "wb") as target:
            target.write(b"YQ==\n!prefix\nYg==\ndone\n")
        with pytest.raises(ValueError):
            output._read(SimpleNamespace(stdout=source), lambda: None)
    assert output.packets.get_nowait() == "YQ==" and output.packets.empty()
    log = capsys.readouterr().out
    assert "reason=prefix" in log and "YQ==" not in log and "Yg==" not in log


def test_mismatch_notifies_parent_before_peer_teardown(monkeypatch, capsys):
    from eva.voice_service import display_reader as reader

    async def close():
        assert capsys.readouterr().out == "!final\n"

    async def render(_):
        raise reader.TranscriptMismatch(partial=False)

    rtc = SimpleNamespace(RTCPeerConnection=lambda _: SimpleNamespace(close=close),
                          RTCConfiguration=lambda **_: None)
    monkeypatch.setattr(reader, "render", render)
    monkeypatch.setattr(reader, "import_module", lambda _: rtc)
    with pytest.raises(reader.TranscriptMismatch):
        asyncio.run(reader.main())
