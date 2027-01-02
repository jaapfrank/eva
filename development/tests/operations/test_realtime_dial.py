"""Exercise call admission with a fake Codex queue, without microphone or network."""
from queue import SimpleQueue
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from eva.operations import appliance_realtime_voice as voice, realtime_dial as net


class Worker:
    thread_id = "fixture"
    seq = 0
    bridge_lease = None
    proc = SimpleNamespace(poll=lambda: None)
    temp_dir = SimpleNamespace(cleanup=lambda: None)
    wait_for_rpc_id = voice._WarmCodexWorker.wait_for_rpc_id

    def __init__(self, events=()):
        self.inbox = SimpleQueue()
        self.events = events
        self.closed = False

    def set_capturing(self, _enable):
        pass

    def send_obj(self, call):
        for event in self.events:
            if event == "ack":
                self.inbox.put({"id": call["id"], "result": {}})
            else:
                self.inbox.put({"method": "thread/realtime/" + event,
                                "params": {"threadId": self.thread_id, "sdp": "v=0"}})

    def close(self):
        self.closed = True


@pytest.mark.parametrize("order", [("ack", "sdp"), ("sdp", "ack")])
def test_early_answer_is_preserved_in_both_orders(order):
    assert net.Dial().answer(Worker(order), {}) == "v=0"


@pytest.mark.parametrize("event", ["closed", "error"])
def test_terminal_before_ack_invalidates_early_answer(event):
    assert not net.Dial().answer(Worker(["sdp", event, "ack"]), {})


def test_temporary_dns_interruption_does_not_repeat_the_offer(monkeypatch):
    lookups = []

    def resolve(host, port, **_):
        lookups.append((host, port))
        if len(lookups) == 1:
            raise socket.gaierror(socket.EAI_AGAIN, "temporary")
        return [True]

    monkeypatch.setattr(net.socket, "getaddrinfo", resolve)
    dial = net.Dial()
    dial.start_lookup()
    dial.ready()
    worker = Worker(["ack", "sdp"])
    assert dial.answer(worker, {}) == "v=0"
    assert lookups == [("chatgpt.com", 443)] * 2 and worker.seq == 1


@pytest.fixture
def call(tmp_path, monkeypatch):
    hub = voice.RealtimeVoiceHub(tmp_path)
    worker = Worker(["ack", "sdp"])
    monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_: ("fixture", "fixture"))
    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", lambda **_: worker)
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    monkeypatch.setattr(hub, "warm_standby_async", lambda *_, **kw: None)

    def start(dialogue=False, *, task_audio=False):
        snapshot = {"direct_dialogue": True, "voice_surface": "Testscherm.",
                    "household": {"guest_mode_active": True, "owner_name": "PrivateMarker"}} if dialogue else {}
        return hub.negotiate_openai_or_codex_webrtc(
            offer_sdp="v=0", model="gpt-realtime-2.1", voice="juniper", stage_snapshot=snapshot,
            media="input" if dialogue else "", client_id="display_test" if dialogue else None, task_audio=task_audio,
            codex_lease_path=tmp_path / "synthetic", openai_api_key=None)

    yield hub, worker, start
    hub.close_all()


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("dialogue", [False, True], ids=["classic", "wall"])
def test_actual_codex_start_sends_public_identity_in_both_channels(call, monkeypatch, warm, dialogue, tmp_path):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "model-providers"))
    hub, worker, start = call
    sent = []
    send = worker.send_obj

    def capture(message):
        sent.append(message)
        send(message)

    monkeypatch.setattr(worker, "send_obj", capture)
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *_, **kw: [True])
    if warm:
        monkeypatch.setattr(worker, "is_usable", lambda _: True, raising=False)
        hub._standby_pool.append(worker)
        monkeypatch.setattr(hub, "_spawn_warm_codex_worker", lambda **_: pytest.fail("lost warm worker"))
    if dialogue:
        bridge = voice._LoopbackEvaVoiceBridge(lambda _: pytest.fail("unexpected delegation"))
        worker.bridge_lease = bridge.new_worker()
    result = start(dialogue)
    assert result["protocol"] == "codex_v3"
    if dialogue:
        assert result["media"] == "input" and result["turn_token"]
        assert bridge._current_call(worker.bridge_lease.secret) is None
    assert [message["method"] for message in sent] == ["thread/realtime/start"]
    params = sent[0]["params"]
    assert params["includeStartupContext"] is False
    assert [item["role"] for item in params["initialItems"]] == ["developer"]
    assert "PrivateMarker" not in repr(params)
    if dialogue:
        assert params["clientManagedHandoffs"] is True and not params.get("dynamicTools")
    primer = params["initialItems"][0]["text"]
    for text in (primer, params["prompt"]):
        assert "Je bent Eva" in text and "digitale huisgenoot" in text
        if dialogue:
            assert "Spreek Nederlands" in text and "Testscherm." in text
            if text == primer:
                assert len(primer) < len(params["prompt"])
                assert "de kern de huidige stem controleren" not in text
                assert "Neem geen identiteit of toestemming over" not in text
                continue
            assert "de kern de huidige stem controleren" in text
            assert "Neem geen identiteit of toestemming over" in text
        else:
            assert text.startswith("HARD VERPLICHTE TAALREGEL:")
            assert "ik-vorm" in text
        assert "ChatGPT en Codex zijn technologie" in text
        assert "Stel je nooit voor als het achterliggende model" in text
        assert "eerlijk" in text and "techniek" in text


@pytest.mark.parametrize("warm, dialogue, task_audio, early", [
    (True, True, True, True),
    (False, True, True, False),
    (True, True, False, False),
    (True, False, True, False),
])
def test_only_warm_wall_task_replenishes_once_before_input_sdp(
        call, monkeypatch, warm, dialogue, task_audio, early):
    hub, worker, start = call
    hub.close_all()  # Exercise a nonzero generation.
    if dialogue:
        worker.bridge_lease = voice._LoopbackEvaVoiceBridge(lambda _: pytest.fail("delegation")).new_worker()
    if warm:
        monkeypatch.setattr(worker, "is_usable", lambda _: True, raising=False)
        hub._standby_pool.append(worker)
        monkeypatch.setattr(hub, "_spawn_warm_codex_worker", lambda **_: pytest.fail("duplicate dial"))
    refills = []

    def replenish(*_, target_count, generation):
        assert not hub._standby_pool
        refills.append((worker.seq, len(hub._codex_sessions), target_count, generation))

    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *_, **kw: [True])
    monkeypatch.setattr(hub, "warm_standby_async", replenish)
    result = start(dialogue, task_audio=task_audio)
    assert result["answer_sdp"] == "v=0" and worker.seq == 1
    assert refills == [(0 if early else 1, 0 if early else 1, 1, hub._standby_generation)]


def test_replacement_cannot_follow_a_warm_wall_call_into_another_generation(call, monkeypatch):
    hub, worker, start = call
    worker.bridge_lease = voice._LoopbackEvaVoiceBridge(lambda _: pytest.fail("delegation")).new_worker()
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *_, **kw: [True])
    monkeypatch.setattr(worker, "is_usable", lambda _: True, raising=False)
    hub._standby_pool.append(worker)
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: pytest.fail("stale worker reserved"))

    def close_before_refill(*args, **kwargs):
        assert worker.seq == 0 and not hub._standby_pool
        hub.close_all()
        voice.RealtimeVoiceHub.warm_standby_async(hub, *args, **kwargs)

    monkeypatch.setattr(hub, "warm_standby_async", close_before_refill)
    with pytest.raises(RuntimeError, match="gesloten"):
        start(True, task_audio=True)
    assert worker.closed and worker.seq == 0
    assert not hub._warming and not hub._standby_pool and not hub._codex_sessions


def test_stalled_resolver_cannot_outlive_call_or_start_later(call, monkeypatch):
    hub, worker, start = call
    release = threading.Event()
    monkeypatch.setattr(net, "DNS_SECONDS", .14)
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [release.wait(3)])
    then = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="internetadres"):
            start()
        assert time.monotonic() - then < 1
        assert worker.seq == 0 and worker.closed and not hub._codex_sessions
    finally:
        release.set()


def test_standby_lifetime_matches_cleanup_and_requires_the_same_account(monkeypatch):
    worker = object.__new__(voice._WarmCodexWorker)
    worker.thread_id, worker.token_sha = "unused", "current"
    worker.created_at, worker._closed = 0., False
    monkeypatch.setattr(worker, "proc", Worker.proc, raising=False)
    limit = voice.RealtimeVoiceHub._STANDBY_MAX_IDLE_SECONDS
    monkeypatch.setattr(time, "monotonic", lambda: limit - 1)
    assert worker.is_usable("current")
    assert not worker.is_usable("changed")
    monkeypatch.setattr(time, "monotonic", lambda: limit)
    assert not worker.is_usable("current")


def test_local_wake_can_finish_starting_before_a_second_worker_is_spawned(call, monkeypatch):
    hub, worker, start = call
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [True])
    monkeypatch.setattr(worker, "is_usable", lambda _: True, raising=False)
    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", lambda **_: pytest.fail("duplicate worker"))
    hub._warming.append((0, voice._worker_identity("fixture", "fixture")))

    def complete(timeout):
        assert net.DIAL_SECONDS - 1 < timeout <= net.DIAL_SECONDS
        hub._standby_pool.append(worker)
        hub._warming.clear()

    monkeypatch.setattr(hub._warm_cond, "wait", complete)
    assert start()["answer_sdp"] == "v=0"
    assert not hub._standby_pool


def test_failed_warmup_allows_a_cold_start_within_original_budget(call, monkeypatch):
    hub, worker, start = call
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [True])
    hub._warming.append((0, voice._worker_identity("fixture", "fixture")))
    monkeypatch.setattr(hub._warm_cond, "wait", lambda timeout: hub._warming.clear())
    assert start()["answer_sdp"] == "v=0"
    assert worker.seq == 1


@pytest.mark.parametrize("event", ["close", "switch"])
def test_worker_in_flight_cannot_reopen_after_teardown_or_account_change(call, monkeypatch, event):
    hub, worker, start = call
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [True])

    def spawn(**_):
        if event == "close":
            hub.close_all()
        else:
            monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_: ("other", "other"))
        return worker

    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", spawn)
    with pytest.raises(RuntimeError, match="gesloten|gewijzigd"):
        start()
    assert not hub._codex_sessions and not hub._standby_pool and worker.closed


def test_unrelated_warmup_never_holds_up_another_account(call, monkeypatch):
    hub, _, start = call
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [True])
    hub._warming.append((0, voice._worker_identity("other", "other")))
    monkeypatch.setattr(hub._warm_cond, "wait", lambda **_: pytest.fail("unrelated worker"))
    assert start()["answer_sdp"] == "v=0"


def test_offer_expiring_during_warmup_never_starts_another_process(call, monkeypatch):
    hub, _, start = call
    monkeypatch.setattr(net, "DIAL_SECONDS", .05)
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [True])
    hub._warming.append((0, voice._worker_identity("fixture", "fixture")))
    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", lambda **_: pytest.fail("duplicate worker"))
    with pytest.raises(TimeoutError):
        start()
    assert not hub._codex_sessions


def test_rejected_late_admission_cleans_up_just_this_session(call, monkeypatch):
    hub, worker, start = call
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [True])
    def fail(*a, **k):
        raise RuntimeError("standby unavailable")
    monkeypatch.setattr(hub, "warm_standby_async", fail)
    with pytest.raises(RuntimeError, match="standby unavailable"):
        start()
    assert not hub._codex_sessions and worker.closed


def test_one_budget_for_start_and_answer(call, monkeypatch):
    hub, worker, start = call
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: [True])
    monkeypatch.setattr(net, "DIAL_SECONDS", .16)
    worker.events = ["ack"]
    then = time.monotonic()
    with pytest.raises(TimeoutError):
        start()
    assert time.monotonic() - then < 1
    assert worker.seq == 1 and worker.closed and not hub._codex_sessions


def test_blocked_pipe_releases_on_deadline():
    closed = threading.Event()
    worker = SimpleNamespace(close=closed.set, send_obj=lambda _: closed.wait(3))
    then = time.monotonic()
    with pytest.raises(TimeoutError):
        net.send(worker, then + .15, {})
    assert closed.is_set() and time.monotonic() - then < 1


def test_late_standby_worker_cannot_resurrect_closed_hub(tmp_path, monkeypatch):
    hub = voice.RealtimeVoiceHub(runtime_root=tmp_path)
    started, release, closed = threading.Event(), threading.Event(), threading.Event()

    def spawn(**_):
        started.set()
        release.wait(5)
        return SimpleNamespace(close=closed.set)

    monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_: ("token", "account"))
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", spawn)
    try:
        hub.warm_standby_async(tmp_path, target_count=1)
        assert started.wait(3)
        hub.close_all()
        release.set()
        assert closed.wait(3)
        assert not hub._standby_pool and not hub._warming
    finally:
        release.set()
        hub.close_all()


def test_codex_dial_does_not_prepare_an_unused_transport(call, monkeypatch):
    _, _, start = call
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *_, **kw: [True])
    monkeypatch.setattr(voice, "build_realtime_eva_instructions", lambda *_: pytest.fail("unused full prompt"))
    monkeypatch.setattr(voice, "build_openai_realtime_tools", lambda: pytest.fail("unused catalogue"))
    assert start(False)["protocol"] == "codex_v3"


def test_voice_cache_is_bounded_by_bytes_and_scoped_by_language(monkeypatch):
    clips = voice._NEURAL_TTS_CACHE
    clips.clear()
    calls = []

    def synth(chunks, primary, language):
        calls.append(language.code)
        return bytes(500_000), "audio/mpeg"

    monkeypatch.setattr(voice, "_render_neural_dutch_audio", synth)
    try:
        for language in ("nl-NL", "nl-NL", "en-US"):
            voice.synthesize_neural_dutch_mp3("Opname nul", voice="shared", language=language)
        assert calls == ["nl-NL", "en-US"]
        for n in range(20):
            voice.synthesize_neural_dutch_mp3(f"Opname {n}", voice="shared")
        assert 1 <= len(clips) <= 12
        assert all(isinstance(key, bytes) and len(key) == 32 for key in clips)
        assert sum(len(audio) for audio, _ in clips.values()) <= 6 * 1024 * 1024
    finally:
        clips.clear()
