import asyncio
import pytest
from livekit.agents import AgentSession
from eva.voice_service.agent import BridgeState, EvaAgent

class SpeechCapture:
    def __init__(self): self.spoken = []
    def say(self, text, **kwargs):
        from types import SimpleNamespace
        self.spoken.append(text)
        return SimpleNamespace(interrupted=False, done=lambda: True, chat_items=[])

class Backend:
    def __init__(self):
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.calls = []
    async def events(self, payload):
        self.calls.append(payload)
        if payload["text"] == "Onderzoek het onderwerp":
            self.started.set()
            await self.release.wait()
            text = "Het echte resultaat is binnen."
        else:
            text = "Je tweede vraag is ontvangen."
        yield {"type": "final", "reply": {"text": text}}

@pytest.mark.asyncio
async def test_livekit_background_tool_allows_second_turn_without_duplicate_dispatch():
    backend = Backend()
    state = BridgeState(backend)
    agent = EvaAgent(state)
    heard = []
    async with AgentSession() as session:
        @session.on("conversation_item_added")
        def item_added(event):
            if event.item.type == "message" and event.item.role == "assistant": heard.append(event.item.text_content)
        await session.start(agent)
        await asyncio.wait_for(session.run(user_input="Onderzoek het onderwerp"), 5)
        await asyncio.wait_for(backend.started.wait(), 5)
        assert state.active
        await asyncio.wait_for(session.run(user_input="Hoe gaat het?"), 5)
        for _ in range(100):
            if any("tweede" in item for item in heard): break
            await asyncio.sleep(.02)
        assert any("tweede" in item for item in heard), heard
        assert len(state.active) == 1
        backend.release.set()
        for _ in range(100):
            if any("resultaat" in item for item in heard): break
            await asyncio.sleep(.02)
        assert any("resultaat" in item for item in heard), heard
        assert len(backend.calls) == 2
        assert backend.calls[1]["active_work"][0]["text"] == "Onderzoek het onderwerp"


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["error", "corrected_final"])
async def test_pending_draft_is_discarded_on_error_or_changed_final(ending):
    import json
    class PartialBackend:
        async def events(self, payload):
            yield {"type": "delta", "text": "Ik heb het bestand definitief gewijzigd"}
            await asyncio.sleep(.02)
            if ending == "error":
                yield {"type": "error"}
            else:
                yield {"type": "final", "reply": {"text": "Het bestand is niet gewijzigd."}}
    updates = []
    class Context:
        session = SpeechCapture()
        async def update(self, value, **kwargs): updates.append(json.loads(value))
    state = BridgeState(PartialBackend())
    ctx = Context()
    await EvaAgent(state).eva_turn(ctx, "test-message", "Test")
    speech = ctx.session.spoken
    assert len(speech) == 1, speech
    assert "definitief gewijzigd" not in speech[0]
    assert speech[0].startswith("Het antwoord is niet bevestigd" if ending == "error" else "Het bestand is niet gewijzigd.")
    assert not state.active


@pytest.mark.asyncio
async def test_stopped_work_keeps_stop_status_when_backend_terminates():
    import json
    class StoppedBackend:
        async def events(self, payload):
            yield {"type": "delta", "text": "Dit oude resultaat mag niet terugkomen"}
            yield {"type": "task_stop_requested", "message_id": "voice:session:target"}
            yield {"type": "error"}
    updates, events = [], []
    class Context:
        session = SpeechCapture()
        async def update(self, value, **kwargs): updates.append(json.loads(value))
    state = BridgeState(StoppedBackend(), events.append)
    ctx = Context()
    await EvaAgent(state).eva_turn(ctx, "target", "Test")
    assert not ctx.session.spoken
    assert events[-1] == {"type": "task_stop_requested", "message_id": "target"}
    assert not any(item["type"] == "speech" for item in updates)
    assert not state.active


@pytest.mark.asyncio
async def test_cancelled_generation_does_not_consume_user_before_tool_admission():
    import json
    from livekit.agents import llm
    from eva.voice_service.agent import EvaLLM
    backend = Backend()
    state = BridgeState(backend)
    model = EvaLLM(state)
    chat = llm.ChatContext()
    chat.add_message(role="user", content="Hoe gaat het?")
    calls = []
    for _ in range(2):
        async with model.chat(chat_ctx=chat) as stream:
            async for chunk in stream:
                if chunk.delta and chunk.delta.tool_calls:
                    calls.extend(chunk.delta.tool_calls)
        assert not state.dispatched
    assert len(calls) == 2
    assert calls[0].arguments == calls[1].arguments
    class Context:
        session = SpeechCapture()
        async def update(self, value, **kwargs): pass
    agent = EvaAgent(state)
    arguments = json.loads(calls[0].arguments)
    await agent.eva_turn(Context(), **arguments)
    await agent.eva_turn(Context(), **arguments)
    assert len(backend.calls) == 1
    assert state.dispatched


@pytest.mark.asyncio
async def test_barge_in_drops_spoken_tail_and_replays_only_unheard_queued_result():
    from types import SimpleNamespace
    from livekit.agents import llm
    state = BridgeState(Backend())
    agent = EvaAgent(state)
    session = SpeechCapture()
    agent.deliver(session, "first", "De lange eerste uitleg.")
    agent.deliver(session, "second", "Het andere onderzoek is klaar.")
    state.active["still-running"] = "Nog een onderzoek"
    state.deliveries["first"] = SimpleNamespace(interrupted=True, done=lambda: True,
        chat_items=[llm.ChatMessage(role="assistant", content=["De lange"], interrupted=True)])
    state.deliveries["second"] = SimpleNamespace(interrupted=True, done=lambda: True, chat_items=[])
    agent.replay_unheard(session)
    assert session.spoken == ["De lange eerste uitleg.", "Het andere onderzoek is klaar.",
                              "Het andere onderzoek is klaar."]
    assert state.active == {"still-running": "Nog een onderzoek"}
    assert not state.suppressed
    agent.replay_unheard(session)
    assert len(session.spoken) == 3


@pytest.mark.asyncio
async def test_explicit_first_part_arrives_before_work_finishes_on_one_speech_handle():
    first_seen = asyncio.Event()
    release = asyncio.Event()
    class ProgressBackend:
        async def events(self, payload):
            yield {"type": "spoken_update", "text": "Een regenboog ontstaat door gebroken zonlicht."}
            await release.wait()
            yield {"type": "final", "reply": {"text": "Elke kleur buigt anders af."}}
    class Session:
        def __init__(self): self.sources = []
        def say(self, source, **kwargs):
            from types import SimpleNamespace
            self.sources.append(source)
            return SimpleNamespace(interrupted=False, done=lambda: False, chat_items=[])
    class Context:
        session = Session()
        async def update(self, *args, **kwargs): pass
    state = BridgeState(ProgressBackend())
    ctx = Context()
    work = asyncio.create_task(EvaAgent(state).eva_turn(ctx, "first", "Leg uit"))
    for _ in range(100):
        if ctx.session.sources: break
        await asyncio.sleep(.01)
    stream = ctx.session.sources[0]
    assert "gebroken zonlicht" in await asyncio.wait_for(anext(stream), 1)
    assert not work.done()
    release.set()
    await work
    assert "anders af" in await asyncio.wait_for(anext(stream), 1)
    with pytest.raises(StopAsyncIteration): await anext(stream)
    assert len(ctx.session.sources) == 1


@pytest.mark.asyncio
async def test_interrupting_first_part_does_not_create_new_handle_for_continuation():
    from types import SimpleNamespace
    state = BridgeState(Backend())
    agent = EvaAgent(state)
    session = SpeechCapture()
    agent.deliver(session, "first", "Een regenboog is gebroken zonlicht.", final=False)
    first_handle = state.deliveries["first"]
    first_handle.interrupted = True
    agent.deliver(session, "first", "Dit is het vervolg.")
    assert state.deliveries["first"] is first_handle
    assert len(session.spoken) == 1


@pytest.mark.asyncio
async def test_real_tts_stream_emits_short_first_part_before_backend_continuation():
    import struct
    from types import SimpleNamespace
    from eva.voice_service.media import streaming_speech_output
    requested = asyncio.Event()
    texts = []
    class Source:
        async def synthesize(self, text):
            texts.append(text)
            requested.set()
            yield SimpleNamespace(data=struct.pack("<h", 1000) * 2400, mime_type="audio/pcm")
    adapter = streaming_speech_output(Source())
    stream = adapter.stream()
    stream.push_text("Door lichtbreking. ")
    async def consume():
        return await anext(stream)
    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(requested.wait(), 2)
        assert [text.strip() for text in texts] == ["Door lichtbreking."]
        event = await asyncio.wait_for(task, 2)
        assert event.frame.samples_per_channel > 0
    finally:
        await stream.aclose()
        await adapter.aclose()
        if not task.done(): task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_waiting_first_part_does_not_block_second_core_turn_after_interrupt():
    class ProgressBackend(Backend):
        async def events(self, payload):
            self.calls.append(payload)
            if payload["text"] == "Onderzoek het onderwerp":
                yield {"type": "spoken_update", "text": "Ik vergelijk de openbare bronnen over dit onderwerp."}
                self.started.set()
                await self.release.wait()
                text = "Het onderzoek is afgerond."
            else:
                text = "Je tweede vraag is ontvangen."
            yield {"type": "final", "reply": {"text": text}}
    backend = ProgressBackend()
    state = BridgeState(backend)
    async with AgentSession() as session:
        await session.start(EvaAgent(state))
        async def first_turn():
            await session.run(user_input="Onderzoek het onderwerp")
        first = asyncio.create_task(first_turn())
        try:
            await asyncio.wait_for(backend.started.wait(), 5)
            await asyncio.wait_for(session.interrupt(), 5)
            async def second_turn():
                await session.run(user_input="Hoe gaat het?")
            second = asyncio.create_task(second_turn())
            for _ in range(100):
                if len(backend.calls) == 2: break
                await asyncio.sleep(.01)
            assert len(backend.calls) == 2
            assert backend.calls[1]["active_work"][0]["text"] == "Onderzoek het onderwerp"
        finally:
            backend.release.set()
            await asyncio.wait_for(first, 5)
            if "second" in locals(): await asyncio.wait_for(second, 5)
        for _ in range(100):
            if not state.active: break
            await asyncio.sleep(.01)
        assert not state.active
        assert "Het onderzoek is afgerond." in state.results.values()


@pytest.mark.asyncio
async def test_native_session_outputs_first_audio_while_backend_is_still_waiting():
    import struct
    from types import SimpleNamespace
    from livekit.agents.voice import io
    from eva.voice_service.media import streaming_speech_output
    first_audio = asyncio.Event()
    release = asyncio.Event()
    class Source:
        async def synthesize(self, text):
            yield SimpleNamespace(data=struct.pack("<h", 1000) * 2400, mime_type="audio/pcm")
    class Sink(io.AudioOutput):
        def __init__(self):
            super().__init__(label="test", capabilities=io.AudioOutputCapabilities(pause=False), sample_rate=24000)
            self.duration = 0
            self.frames = 0
        async def capture_frame(self, frame):
            await super().capture_frame(frame)
            self.duration += frame.samples_per_channel / frame.sample_rate
            self.frames += 1
            first_audio.set()
        def flush(self):
            super().flush()
            self.on_playback_finished(playback_position=self.duration, interrupted=False)
        def clear_buffer(self):
            self.on_playback_finished(playback_position=self.duration, interrupted=True)
    class WaitingBackend:
        async def events(self, payload):
            yield {"type": "spoken_update", "text": "Door lichtbreking."}
            await release.wait()
            yield {"type": "final", "reply": {"text": "Elke kleur buigt anders af."}}
    adapter = streaming_speech_output(Source())
    async with AgentSession(tts=adapter) as session:
        sink = Sink()
        session.output.audio = sink
        await session.start(EvaAgent(BridgeState(WaitingBackend())))
        async def run(): await session.run(user_input="Leg uit")
        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(first_audio.wait(), 3)
            assert not release.is_set()
            await asyncio.wait_for(session.interrupt(), 3)
            frames_after_interrupt = sink.frames
        finally:
            release.set()
            await asyncio.wait_for(task, 5)
        await asyncio.sleep(.05)
        assert sink.frames == frames_after_interrupt
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["final", "error"])
async def test_new_answer_precedes_unheard_replay_and_keeps_exclusions(ending):
    from types import SimpleNamespace as NS
    from livekit.agents import llm
    class CurrentBackend:
        async def events(self, payload):
            assert session.spoken == []
            yield ({"type": "final", "reply": {"text": "Your new answer."}}
                   if ending == "final" else {"type": "error"})
    state = BridgeState(CurrentBackend())
    session = SpeechCapture()
    for key in ("unheard", "partly-heard", "durable", "stopped"):
        state.delivery_text[key] = key
        state.deliveries[key] = NS(interrupted=True, done=lambda: True,
            chat_items=[llm.ChatMessage(role="assistant", content=["Already heard"])] if key == "partly-heard" else [])
    state.background_returns.add("durable")
    state.suppressed.add("stopped")
    agent = EvaAgent(state)
    await agent.on_user_turn_completed(None, NS(id="new-user"))
    assert session.spoken == []
    state.message_users["new"] = "new-user"
    class Context:
        async def update(self, *args, **kwargs): pass
    ctx = Context(); ctx.session = session
    await agent.eva_turn(ctx, "new", "How are you?")
    assert len(session.spoken) == 2
    assert session.spoken[0].startswith("Your new answer." if ending == "final" else "Het antwoord is niet bevestigd")
    assert session.spoken[1] == "unheard"
    agent.replay_unheard(session)
    assert len(session.spoken) == 2


@pytest.mark.asyncio
async def test_older_completion_cannot_replay_before_newer_pending_turn():
    from types import SimpleNamespace as NS
    class CurrentBackend:
        async def events(self, payload):
            await agent.on_user_turn_completed(None, NS(id="newer-user"))
            yield {"type": "final", "reply": {"text": "Older answer."}}
    state = BridgeState(CurrentBackend())
    state.delivery_text["unheard"] = "Unheard old result."
    state.deliveries["unheard"] = NS(interrupted=True, done=lambda: True, chat_items=[])
    agent = EvaAgent(state)
    class Context:
        session = SpeechCapture()
        async def update(self, *args, **kwargs): pass
    ctx = Context()
    await agent.eva_turn(ctx, "older", "Old question")
    assert ctx.session.spoken == ["Older answer."]
    assert state.deliveries["unheard"].interrupted


@pytest.mark.asyncio
async def test_delayed_old_tool_does_not_overwrite_new_user_replay_priority():
    from types import SimpleNamespace as NS
    class CurrentBackend:
        async def events(self, payload):
            yield {"type": "final", "reply": {"text": "Older answer."}}
    state = BridgeState(CurrentBackend())
    state.message_users["old-tool"] = "old-user"
    state.delivery_text["unheard"] = "Unheard old result."
    state.deliveries["unheard"] = NS(interrupted=True, done=lambda: True, chat_items=[])
    agent = EvaAgent(state)
    await agent.on_user_turn_completed(None, NS(id="new-user"))
    class Context:
        session = SpeechCapture()
        async def update(self, *args, **kwargs): pass
    ctx = Context()
    await agent.eva_turn(ctx, "old-tool", "Old question")
    assert state.replay_priority == "new-user"
    assert ctx.session.spoken == ["Older answer."]


@pytest.mark.asyncio
async def test_failed_new_speech_offer_does_not_release_unheard_replay():
    from types import SimpleNamespace as NS
    class CurrentBackend:
        async def events(self, payload):
            yield {"type": "final", "reply": {"text": "New answer."}}
    state = BridgeState(CurrentBackend())
    state.delivery_text["unheard"] = "Unheard old result."
    state.deliveries["unheard"] = NS(interrupted=True, done=lambda: True, chat_items=[])
    offered = []
    class Session:
        def say(self, text, **kwargs):
            offered.append(text)
            raise RuntimeError("session closed")
    class Context:
        session = Session()
        async def update(self, *args, **kwargs): pass
    await EvaAgent(state).eva_turn(Context(), "new", "New question")
    assert offered == ["New answer."]


@pytest.mark.asyncio
async def test_ephemeral_call_ids_and_active_turn_suppression_prevent_livekit_collision():
    import json
    from livekit.agents import llm
    from eva.voice_service.agent import EvaLLM

    state = BridgeState(Backend())
    model = EvaLLM(state)
    chat = llm.ChatContext()
    chat.add_message(role="user", content="Wat is de temperatuur in de woonkamer?")

    calls = []
    for _ in range(2):
        async with model.chat(chat_ctx=chat) as stream:
            async for chunk in stream:
                if chunk.delta and chunk.delta.tool_calls:
                    calls.extend(chunk.delta.tool_calls)
    assert len(calls) == 2
    assert calls[0].call_id != calls[1].call_id
    msg_id = json.loads(calls[0].arguments)["message_id"]
    assert calls[0].call_id.startswith(f"{msg_id}:")

    # While message_id is actively executing in eva_turn, overlapping LLM generation must not re-emit
    state.active[msg_id] = "Wat is de temperatuur in de woonkamer?"
    overlap_calls = []
    async with model.chat(chat_ctx=chat) as stream:
        async for chunk in stream:
            if chunk.delta and chunk.delta.tool_calls:
                overlap_calls.extend(chunk.delta.tool_calls)
    assert overlap_calls == []


def test_turn_metadata_survives_livekit_binding():
    import ast
    import inspect
    import textwrap

    turn = EvaAgent(BridgeState(Backend())).eva_turn
    tree = ast.parse(textwrap.dedent(inspect.getsource(EvaAgent)))
    method, = (node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "eva_turn")
    registration, = method.decorator_list
    assert isinstance(registration, ast.Call) and ast.unparse(registration.func) == "function_tool"
    hints, = (ast.literal_eval(kw.value) for kw in registration.keywords if kw.arg == "annotations")
    assert all(type(value) is bool for value in hints.values())
    assert getattr(turn, "annotations", None) == hints == {
        "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True,
    }
