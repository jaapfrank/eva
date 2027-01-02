"""No provider, microphone or network. A clip never carries action authority."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from starlette.responses import StreamingResponse

from eva.operations.display_speech import speak

from eva.operations import display_stream as ds
from eva.operations.voice_core_session import CoreTurns, InactiveTurn, microphone, submit_voice_turn
from tests.operations.test_voice_core_session import call as voice_call, local_reader, wall_open


def test_task_repeat_notice_is_exact_and_single_use(voice_call, monkeypatch):
    from eva.operations.display_speech import TASK_NOTICE
    service, request, _ = voice_call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = True
    monkeypatch.setattr(ds, "response", lambda *args: args[4])
    payload = dict(request, speech_for="notice_42", stream_audio=True, text=TASK_NOTICE)
    with pytest.raises(InactiveTurn):
        speak(service, {**payload, "text": TASK_NOTICE + " Nog iets."})
    assert speak(service, payload) == TASK_NOTICE
    with pytest.raises(InactiveTurn):
        speak(service, payload)


def fake_output(monkeypatch, turns):
    output = turns.reader = ds._Output()
    output.packets.put("bXAz")
    output.packets.put(None)
    monkeypatch.setattr(ds._Output, "run", lambda *_: ds._CAPACITY.release())
    return output


@pytest.mark.parametrize("voiced", [False, True])
def test_prepared_offer_stays_local_to_one_microphone(voice_call, wall_open, local_reader, monkeypatch, voiced):
    import base64

    from eva.operations import wall_task_audio
    from eva.operations.voice_core_session import prepare_voice_audio

    service, previous, handler = voice_call
    hub = service._realtime_hub
    data = wall_open(service)
    live, turns = microphone(hub, data)
    output = turns.reader
    assert output and output.local_only and not output.connect.is_set()
    assert not output.submitted.is_set() and not turns.expected
    ds.warm_reader(service, live, turns)
    assert turns.reader is output
    other, old = microphone(hub, previous)
    ds.warm_reader(service, other, old)
    assert old.reader is None
    local_reader.spawn.assert_called_once()
    packet = dict(session_id=data["session_id"], turn_id="local_1", turn_token=data["turn_token"],
                  task_audio=True, offset=0, final=False, pcm=base64.b64encode(bytes(10240)).decode())
    monkeypatch.setattr(wall_task_audio, "_clips", {})
    monkeypatch.setattr(wall_task_audio, "_start", lambda *_: None)
    with pytest.raises(InactiveTurn):
        prepare_voice_audio(service, dict(packet, turn_token=previous["turn_token"]))
    assert not prepare_voice_audio(service, packet)["matched"]
    assert not output.connect.is_set()
    local_reader.provider.assert_not_called()
    if voiced:
        packet["pcm"] = base64.b64encode(bytes((0, 8)) * 5120).decode()
        assert not prepare_voice_audio(service, packet)["matched"]
        assert local_reader.ready.wait(2)
        local_reader.provider.assert_called_once()
        assert local_reader.provider.call_args.args[1] == {
            "session_id": data["session_id"], "turn_token": data["turn_token"], "offer_sdp": "local SDP",
            "core_voice": 1, "for_live_call": False, "media": "render"}
        assert not output.submitted.is_set() and not output.text
    hub.stop_session(data["session_id"])
    local_reader.released()
    local_reader.spawn.assert_called_once()
    assert output.stop.is_set()
    assert microphone(hub, previous)[1] is old
    handler.assert_not_called()


def test_stream_requires_exact_core_text_and_new_authority_for_every_replay(voice_call, monkeypatch):
    service, request, handler = voice_call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = True
    output = fake_output(monkeypatch, turns)
    body = dict(request, stream_audio=True)
    words = submit_voice_turn(service, body)["text"]
    read = dict(body, speech_for=request["turn_id"], text=words)
    with pytest.raises(InactiveTurn):
        speak(service, dict(read, text=words + "!"))
    response = speak(service, read)
    assert isinstance(response, StreamingResponse)
    assert response.media_type == "application/x-ndjson"
    assert "no-store" in response.headers["cache-control"]
    assert output.claimed

    async def consume(resp):
        return [json.loads(chunk) async for chunk in resp.body_iterator]

    assert asyncio.run(consume(response)) == [
        {"turn_id": "turn_1", "mp3": "bXAz"}, {"turn_id": "turn_1", "done": True}]
    with pytest.raises(InactiveTurn):
        speak(service, read)
    assert turns.last_clip
    submit_voice_turn(service, dict(body, turn_id="next"))
    replay = speak(service, dict(read, speech_for="next"))
    assert asyncio.run(consume(replay))[0] == {"turn_id": "next", "mp3": "bXAz"}
    assert turns.last_clip is None
    assert handler.call_count == 2


def test_pcm_preserves_samples_and_flushes_the_tail(voice_call, monkeypatch, capsys):
    import base64
    from eva.voice_service.display_reader import PcmPackets

    samples = bytes(range(256)) * 30 + b"ab"
    codec = PcmPackets()
    codec.send(SimpleNamespace(planes=[samples + b"pad"], samples=len(samples)//2))
    codec.send(None)
    blocks = capsys.readouterr().out.splitlines()
    assert [len(base64.b64decode(b)) for b in blocks] == [1920] * 4 + [2]
    assert b"".join(base64.b64decode(b) for b in blocks) == samples
    service, request, handler = voice_call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = True
    out = fake_output(monkeypatch, turns)
    out.packets.get_nowait()
    out.packets.get_nowait()
    for block in blocks:
        out.packets.put(block)
    out.packets.put(None)
    body = dict(request, stream_audio=True)
    words = submit_voice_turn(service, body)["text"]
    read = dict(body, speech_for=request["turn_id"], text=words)
    response = speak(service, read)
    assert isinstance(response, StreamingResponse)

    async def consume(stream: StreamingResponse):
        packets = []
        async for part in stream.body_iterator:
            assert isinstance(part, str)
            packets.append(json.loads(part))
        return packets

    assert asyncio.run(consume(response)) == [
        *({"turn_id": "turn_1", "pcm24": b} for b in blocks), {"turn_id": "turn_1", "done": True}]
    with pytest.raises(InactiveTurn):
        speak(service, read)
    assert handler.call_count == 1


def test_delayed_preview_cannot_cancel_active_player(monkeypatch):
    turns = CoreTurns()
    turns.server_audio = True
    turns.admit("now")
    out = fake_output(monkeypatch, turns)
    out.claimed = True
    for tid in ("now", "later"):
        ds.prepare(None, None, turns, tid, speculative=True, preview="Andere tekst")
    assert turns.reader is out and not out.stop.is_set() and not out.key


def test_changed_public_result_discards_tentative_audio(monkeypatch):
    turns = CoreTurns()
    turns.server_audio = True
    out = fake_output(monkeypatch, turns)
    ds.prepare(None, None, turns, "now", speculative=True, preview="Elf uur")
    turns.admit("now")
    ds.response(None, None, turns, "now", "Twaalf uur", lambda: None, None)
    assert out.stop.is_set() and turns.reader is not out
    assert turns.reader.text == "Twaalf uur"


@pytest.mark.parametrize("reason", ["pairing", "guest", "new_turn"])
def test_access_change_terminates_response(voice_call, monkeypatch, reason):
    from eva.operations import wall_dashboard
    service, request, _ = voice_call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = True
    output = fake_output(monkeypatch, turns)
    rights = SimpleNamespace(guest=False, paired=True)
    service._load_state = lambda: {}
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: rights.guest)
    words = submit_voice_turn(service, request)["text"]
    read = dict(request, stream_audio=True, speech_for=request["turn_id"], text=words)
    response = speak(service, read, permitted=lambda: rights.paired)
    assert isinstance(response, StreamingResponse)
    if reason == "new_turn":
        turns.admit("next")
    elif reason == "guest":
        rights.guest = True
    else:
        rights.paired = False

    async def consume():
        return [chunk async for chunk in response.body_iterator]

    assert not asyncio.run(consume())
    assert output.stop.is_set() and not turns.last_clip


def test_preview_budget_survives_direct_dialogue_but_is_bounded():
    turns = CoreTurns()
    turns.server_audio = True
    for index in range(5):
        for _ in range(12):
            turns.preview(str(index))
        with pytest.raises(InactiveTurn):
            turns.preview(str(index))
    with pytest.raises(InactiveTurn):
        turns.preview("another")

def test_only_public_pcm_can_cross_calls_after_new_core_check(voice_call, monkeypatch):
    from eva.operations.appliance_core_reply import spoken_result
    from eva.operations import wall_dashboard

    service, request, handler = voice_call
    service._load_state = lambda: {}
    rights = SimpleNamespace(guest=False, paired=True)
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: rights.guest)
    monkeypatch.setattr(ds, "_FACTS", {})
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = True
    scope = ("model", "voice", "nl", "display")
    turns.render_scope = scope
    fake_output(monkeypatch, turns)
    words = "Het is elf uur."
    handler.return_value = spoken_result(words, "core:public-computation")

    async def consume(stream):
        return [json.loads(chunk) async for chunk in stream.body_iterator]

    def read(tid):
        reply = submit_voice_turn(service, dict(request, turn_id=tid))
        assert reply["public_fact"] is True
        return speak(service, dict(request, speech_for=tid, text=words, stream_audio=True),
                     permitted=lambda: rights.paired)

    stream = read("a")
    rights.guest = True
    assert asyncio.run(consume(stream))[0]["pcm24"] == "bXAz"
    assert ds._fact_audio(scope, ds._digest(words))
    assert not ds._fact_audio(scope, ds._digest(words + "!"))
    assert not ds._fact_audio(("model", "other", "nl", "display"), ds._digest(words))
    assert not turns.last_clip
    monkeypatch.setattr(ds, "_reserve", lambda *_a, **_kw: pytest.fail("new render"))
    assert asyncio.run(consume(read("b")))[0]["turn_id"] == "b"
    stream = read("c")
    rights.paired = False
    assert not asyncio.run(consume(stream))
    handler.return_value = spoken_result(words, "model")
    assert "public_fact" not in submit_voice_turn(service, dict(request, turn_id="d", public_fact=True))
    with pytest.raises(InactiveTurn):
        speak(service, dict(request, speech_for="d", text=words + "!", stream_audio=True))
    assert handler.call_count == 4


@pytest.mark.parametrize("preview", [False, True])
def test_cached_public_audio_needs_no_reader_even_during_handoff(voice_call, monkeypatch, preview):
    from eva.operations.appliance_core_reply import PublicFact
    from eva.operations.voice_core_session import prepare_voice_turn

    service, request, handler = voice_call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = True
    turns.render_scope = ("model", "voice", "nl", "display")
    monkeypatch.setattr(ds, "_FACTS", {})
    handler.return_value = PublicFact("Dat is 24.")
    ds._fact_audio(turns.render_scope, ds._digest(handler.return_value), ("bXAz",))
    body = dict(request, transcript="Hoeveel is 18 plus 6?", stream_audio=True)
    with monkeypatch.context() as blocked:
        blocked.setattr(ds, "_reserve", lambda *_a, **_kw: pytest.fail("unnecessary reader"))
        if preview:
            assert prepare_voice_turn(service, dict(body, handoff=True))["text"] is None
            handler.assert_not_called()
        result = submit_voice_turn(service, body)
        assert result["public_fact"]
        handler.assert_called_once_with(body["transcript"])
        read = dict(body, speech_for=body["turn_id"], text=result["text"])
        with pytest.raises(InactiveTurn):
            speak(service, dict(read, text="Dat is 25."))
        async def consume(stream):
            return [json.loads(chunk) async for chunk in stream.body_iterator]

        assert asyncio.run(consume(speak(service, read))) == [
            {"turn_id": body["turn_id"], "pcm24": "bXAz"}, {"turn_id": body["turn_id"], "done": True}]
    # A cache miss or corrected final answer still has to get its own reader.
    handler.return_value = PublicFact("Dat is 25.")
    monkeypatch.setattr(ds._Output, "run", lambda *_: ds._CAPACITY.release())
    submit_voice_turn(service, dict(body, turn_id="next"))
    assert isinstance(speak(service, dict(read, speech_for="next", text="Dat is 25.")), StreamingResponse)
    assert turns.reader.text == "Dat is 25."


@pytest.mark.parametrize("question", ["Is de kaart klaar?", "Hoe ver ben je?"])
def test_task_preview_defers_a_new_connection_until_the_current_answer_is_known(voice_call, monkeypatch, question):
    import time
    from eva.operations.voice_core_session import prepare_voice_turn

    service, request, handler = voice_call
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = True
    turns.last_clip = (ds._digest("Oude stand."), time.monotonic() + 10, ("bXAz",), ("owner", ""))
    body = dict(request, transcript=question, stream_audio=True)
    handler.return_value = "Nieuwe stand."
    with monkeypatch.context() as blocked:
        blocked.setattr(ds, "_reserve", lambda *_a, **_kw: pytest.fail("unnecessary reader"))
        assert prepare_voice_turn(service, dict(body, handoff=True))["text"] is None
        result = submit_voice_turn(service, body)
    monkeypatch.setattr(ds._Output, "run", lambda *_: ds._CAPACITY.release())
    stream = speak(service, dict(body, speech_for=body["turn_id"], text=result["text"]))
    assert isinstance(stream, StreamingResponse)
    assert stream.headers["X-Eva-Buffered-Audio"] == "0"
    assert turns.reader.text == "Nieuwe stand."


def test_pcm_keeps_soft_onset_without_queueing_a_silent_first_packet(monkeypatch, capsys):
    import base64
    from array import array
    from eva.voice_service import display_reader

    def frame(value):
        return SimpleNamespace(planes=[array("h", [value] * 480).tobytes()], samples=480)

    async def stream():
        active = display_reader._Signal()
        active.set()
        parts = iter([0] * 4 + [3, 500] + [0] * 16)

        async def receive():
            return next(parts)

        audio = SimpleNamespace(AudioResampler=lambda **_: SimpleNamespace(resample=lambda v: [frame(v)]))
        monkeypatch.setattr(display_reader, "import_module", lambda _: audio)
        await display_reader.stream_audio(SimpleNamespace(recv=receive), active, active, active, pcm=True)

    asyncio.run(stream())
    timing, *lines = capsys.readouterr().out.splitlines()
    kind, onset, prefix = timing.split()
    assert kind == "!timing" and int(onset) >= 0 and int(prefix) == 0
    chunks = [base64.b64decode(b, validate=True) for b in lines]
    assert array("h", chunks[0]) == array("h", [3] * 480 + [500] * 480)
    assert b"".join(chunks[1:]) == bytes(16 * 960)


@pytest.mark.parametrize("stale", [False, True])
def test_one_wall_reader_checks_each_script_and_rejects_old_turns(monkeypatch, capsys, stale):
    from io import StringIO
    import sys

    from eva.voice_service import display_reader

    scripts = ["De lamp staat aan.", 'De lamp "Entrée" staat uit.']
    monkeypatch.setattr(sys, "stdin", StringIO("".join(json.dumps(s) + "\n" for s in scripts)))
    messages = asyncio.Queue()
    messages.put_nowait(json.dumps({"type": "session.started"}))
    sent, completed = [], []

    def send(raw):
        event = json.loads(raw)
        assert event["type"] == "session.context.append" and event["channel"] == "speakable"
        assert len(event["content"]) == 1
        prefix, literal = event["content"][0]["text"].split(": ", 1)
        assert prefix == "Spreek exact uit"
        text = json.loads(literal)
        sent.append(text)
        turn_id = f"answer-{len(sent)}"
        if stale and len(sent) == 2:
            # Even a plausible prefix from the previous turn must not open the gate.
            messages.put_nowait(json.dumps({"type": "output_transcript.added",
                                            "turn_id": "answer-1", "delta": "De lamp staat "}))
        turn = {"role": "assistant", "id": turn_id}
        for item in ({"type": "turn.created", "turn": turn},
                     {"type": "output_transcript.added", "turn_id": turn_id, "delta": text},
                     {"type": "turn.done", "turn": {**turn, "transcript": text}}):
            messages.put_nowait(json.dumps(item))

    async def capture(track, submitted, matched, ended, *, pcm):
        assert pcm
        await submitted.wait()
        await matched.wait()
        await ended.wait()
        completed.append(sent[-1])

    monkeypatch.setattr(display_reader, "stream_audio", capture)
    reader = display_reader.stream_script(SimpleNamespace(send=send), messages, object(),
                                          pcm=True, reuse=True)
    if stale:
        with pytest.raises(ValueError, match="stale"):
            asyncio.run(reader)
    else:
        assert asyncio.run(reader) is None
    assert sent == scripts
    assert completed == (scripts[:1] if stale else scripts)
    assert capsys.readouterr().out.splitlines() == (
        ["ready", "done", "ready"] if stale else ["ready", "done", "ready", "done", "ready"])


@pytest.mark.parametrize("private_task", [False, True])
def test_verified_reader_stays_open_only_for_the_same_speaker(voice_call, monkeypatch, private_task):
    from eva.operations import wall_dashboard

    service, request, _ = voice_call
    service._load_state = lambda: {}
    _, turns = microphone(service._realtime_hub, request)
    turns.server_audio = turns.server_pcm = turns.bind_speaker_turn = True
    guest = False
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: guest)
    now = 100.0
    monkeypatch.setattr(ds, "time", SimpleNamespace(monotonic=lambda: now))
    output = fake_output(monkeypatch, turns)
    output.reusable = True

    async def consume(stream):
        return [json.loads(chunk) async for chunk in stream.body_iterator]

    def read(tid, text, member):
        from eva.operations.display_speech import authorize
        turns.admit(tid)
        turns.reader_identity = ("owner", member)
        turns.private_task = private_task
        authorize(turns, tid, text)
        return speak(service, dict(request, speech_for=tid, text=text, stream_audio=True), permitted=lambda: True)

    assert asyncio.run(consume(read("a", "Een.", "owner")))[0]["turn_id"] == "a"
    assert not output.stop.is_set() and not output.claimed
    now += 20 if private_task else 10
    assert not output.expired()
    output.packets.put("bXAz")
    output.packets.put(None)
    assert asyncio.run(consume(read("b", "Twee.", "owner")))[0]["turn_id"] == "b"
    assert turns.reader is output and not output.stop.is_set()
    read("c", "Twee.", "new")
    assert output.stop.is_set() and turns.reader is not output and turns.reader.text == "Twee."
    guest = True
    with pytest.raises(InactiveTurn):
        read("d", "Privé.", "owner")
    assert turns.reader.stop.is_set()


@pytest.mark.parametrize("private_task, age, lifetime", [(True, 0, 30), (True, 60, 10), (False, 0, 18)])
def test_only_delivered_task_keeps_reader_until_clip_or_transport_deadline(monkeypatch, private_task, age, lifetime):
    now = 100.0
    monkeypatch.setattr(ds, "time", SimpleNamespace(monotonic=lambda: now))
    turns = CoreTurns()
    turns.admit("task")
    turns.server_pcm = True
    turns.private_task = private_task
    turns.reader_identity = ("owner", "one")
    output = fake_output(monkeypatch, turns)
    output.reusable = True
    now += age
    output.idle_since = now

    async def consume():
        stream = ds.response(None, None, turns, "task", "Klaar.", lambda: None, None)
        return [chunk async for chunk in stream.body_iterator]

    output.identity = turns.reader_identity
    assert len(asyncio.run(consume())) == 2
    now += lifetime - .01
    assert not output.expired()
    now += .02
    assert output.expired()


@pytest.mark.parametrize("private_task, frames", [(False, 240), (True, 640)])
@pytest.mark.parametrize("extra", [0, 2])
def test_pcm_clip_limit_counts_both_partial_packets(monkeypatch, private_task, frames, extra):
    import base64

    now = 100.0
    monkeypatch.setattr(ds, "time", SimpleNamespace(monotonic=lambda: now))
    turns = CoreTurns()
    turns.server_pcm = True
    output = turns.reader = ds._Output(capacity=frames + 2)
    output.reusable = True
    for size in (960, *([1920] * (frames - 1)), 960 + extra):
        output.packets.put_nowait(base64.b64encode(bytes(size)).decode())
    output.packets.put_nowait(None)

    async def read(tid, buffered):
        turns.admit(tid)
        turns.private_task = private_task
        turns.reader_identity = ("owner", "one")
        stream = ds.response(None, None, turns, tid, "Klaar.", lambda: None, None)
        assert stream.headers.get("X-Eva-PCM-Frame-Ms") == (None if buffered else "40")
        assert stream.headers["X-Eva-Buffered-Audio"] == ("1" if buffered else "0")
        assert len([part async for part in stream.body_iterator]) == frames + 2

    asyncio.run(read("first", False))
    assert bool(turns.last_clip) == (extra == 0)
    if not extra:
        asyncio.run(read("repeat", True))
        assert output.idle_since == pytest.approx(now + frames * .04)


@pytest.mark.parametrize("gemini", [False, True])
def test_other_streams_do_not_advertise_pcm_framing(monkeypatch, gemini):
    turns = CoreTurns()
    turns.admit("first")
    turns.server_pcm = gemini
    turns.gemini_language = "nl" if gemini else None
    fake_output(monkeypatch, turns)
    stream = ds.response(None, None, turns, "first", "Proef.", lambda: None, None)
    assert "X-Eva-PCM-Frame-Ms" not in stream.headers


@pytest.mark.parametrize("event", ["ready", "turn", "guest", "replacement", "failed"])
def test_capacity_wait_releases_turn_lock_and_rechecks_access(monkeypatch, event):
    from eva.operations import wall_dashboard

    turns = CoreTurns()
    turns.admit("first")
    turns.reader_identity = ("owner", "one")
    service = SimpleNamespace(guest=False, _load_state=lambda: {})
    monkeypatch.setattr(wall_dashboard, "wall_guest", lambda *_: service.guest)
    starts, releases = [], []

    def acquire(*, blocking=True, timeout=None):
        if not blocking:
            return False
        assert timeout == .75 and not turns.lock.locked()
        if event == "turn":
            turns.admit("second")
        if event == "guest":
            service.guest = True
        if event == "replacement":
            turns.reader = ds._Output()
        return True

    def start(*args, **kwargs):
        starts.append(True)
        if event == "failed":
            return None
        turns.reader = ds._Output()
        return turns.reader

    monkeypatch.setattr(ds, "_CAPACITY", SimpleNamespace(acquire=acquire, release=lambda: releases.append(True)))
    monkeypatch.setattr(ds, "_start_reserved", start)

    def read():
        return ds.response(service, None, turns, "first", "Uitkomst.", lambda: None, lambda: True)

    if event == "ready":
        read()
        assert turns.reader.claimed and turns.reader.text == "Uitkomst."
    else:
        with pytest.raises(InactiveTurn):
            read()
    assert len(starts) == int(event in ("ready", "failed"))
    assert len(releases) == int(event != "ready")


def test_failed_reader_wakes_waiting_consumer_after_releasing_capacity(monkeypatch):
    import threading

    slot = threading.BoundedSemaphore(1)
    assert slot.acquire(blocking=False)
    monkeypatch.setattr(ds, "_CAPACITY", slot)
    monkeypatch.delenv("EVA_DISPLAY_READER_PYTHON", raising=False)
    output = ds._Output()
    output.claimed = True
    output.run(None, None, CoreTurns())
    assert output.stop.is_set() and output.failed
    assert slot.acquire(blocking=False)
    assert output.packets.get_nowait() is None
