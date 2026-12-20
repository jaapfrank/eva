"""No household data, microphone, network or real reader."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from eva.operations import display_stream as ds
from eva.operations.voice_core_session import CoreTurns
from eva.voice_service.display_reader import verified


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
