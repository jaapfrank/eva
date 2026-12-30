"""Probe duplicate neural synthesis through the paired Wizard route."""

from concurrent.futures import ThreadPoolExecutor
import sys
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from eva.operations import appliance_realtime_voice as voice
from tests.api.test_appliance_wizard import _paired_client, _service


@pytest.mark.parametrize("timeout", [False, True])
def test_overlapping_identical_speech_shares_one_render(tmp_path, monkeypatch, timeout):
    first_render = Event()
    both_identical_arrived = Event()
    release = Event()
    duplicate_render = Event()
    lock = Lock()
    calls: list[str] = []
    identical = f"Dit is dezelfde testzin voor twee schermen voor proef {timeout}."
    if timeout:
        monkeypatch.setattr(voice, "_NEURAL_TTS_JOIN_TIMEOUT_S", 0.05)
    independent = f"Een andere testzin voor proef {timeout} wacht niet mee."
    identical_arrivals = 0

    class LocalSpeech:
        def __init__(self, text: str, *, voice: str, rate: str):
            self.text = text

        async def stream(self):
            with lock:
                calls.append(self.text)
                first = self.text == identical and calls.count(identical) == 1
                if self.text == identical:
                    (first_render if first else duplicate_render).set()
            if first:
                assert release.wait(5)
            yield {"type": "audio", "data": self.text.encode().ljust(300, b" ")}

    service = _service(tmp_path)
    synthesize = service.synthesize_living_speech

    def counted_synthesis(text: str):
        nonlocal identical_arrivals
        if text == identical:
            with lock:
                identical_arrivals += 1
                if identical_arrivals == 2:
                    both_identical_arrived.set()
        return synthesize(text)

    monkeypatch.setattr(service, "synthesize_living_speech", counted_synthesis)
    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=LocalSpeech))
    route = "/internal/v1/appliance/living/speech"
    with _paired_client(service) as client, ThreadPoolExecutor(max_workers=3) as executor:
        def request(text: str):
            return client.post(route, json={"text": text})

        first = executor.submit(request, identical)
        try:
            assert first_render.wait(3)
            second = executor.submit(request, identical)
            assert both_identical_arrived.wait(3)
            other = executor.submit(request, independent)
            assert other.result(timeout=3).status_code == 200
            assert duplicate_render.wait(0.25) is timeout
            if timeout:
                assert second.result(timeout=3).status_code == 200 and not first.done()
        finally:
            release.set()
        one, two = first.result(timeout=3), second.result(timeout=3)
        assert one.status_code == two.status_code == 200
        assert one.content == two.content == identical.encode().ljust(300, b" ")
        assert request(identical).content == one.content
    print("Provider calls for identical/independent:", calls.count(identical), calls.count(independent))
    assert calls.count(independent) == 1
    assert calls.count(identical) == (2 if timeout else 1)



def test_failed_shared_render_does_not_poison_future_speech(tmp_path, monkeypatch):
    first_render = Event()
    both_arrived = Event()
    release = Event()
    lock = Lock()
    text = "Deze testspraak moet na een tijdelijke storing weer lukken."
    arrivals = render_calls = 0
    audio = b"a" * 300
    service = _service(tmp_path)
    synthesize = service.synthesize_living_speech

    def counted_synthesis(value: str):
        nonlocal arrivals
        with lock:
            arrivals += 1
            if arrivals == 2:
                both_arrived.set()
        return synthesize(value)

    def fake_render(*_args):
        nonlocal render_calls
        with lock:
            render_calls += 1
            first = render_calls == 1
        if first:
            first_render.set()
            assert release.wait(5)
            return None
        return audio, "audio/mpeg"

    monkeypatch.setattr(service, "synthesize_living_speech", counted_synthesis)
    monkeypatch.setattr(voice, "_render_neural_dutch_audio", fake_render)
    route = "/internal/v1/appliance/living/speech"
    with _paired_client(service) as client, ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(client.post, route, json={"text": text})
        try:
            assert first_render.wait(3)
            second = executor.submit(client.post, route, json={"text": text})
            assert both_arrived.wait(3)
        finally:
            release.set()
        assert first.result(timeout=3).status_code == 204
        result = second.result(timeout=3)
        assert result.status_code == 200 and result.content == audio
        assert client.post(route, json={"text": text}).content == audio
    assert render_calls == 2


def test_slow_provider_has_one_shared_retry_across_three_screens(monkeypatch):
    from concurrent.futures import Future
    from threading import Barrier

    waiting = Barrier(2, timeout=5)
    started, retry_started, joining_retry, release = Event(), Event(), Event(), Event()
    requests = []
    calls = []

    class SimultaneousTimeout(Future):
        def __init__(self):
            super().__init__()
            requests.append(self)

        def result(self, timeout=None):
            if self is requests[0]:
                waiting.wait()
                raise TimeoutError
            joining_retry.set()
            return super().result(timeout=5)

    def render(*_args):
        calls.append(True)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        else:
            retry_started.set()
            assert joining_retry.wait(5)
        return b"x" * 300, "audio/mpeg"

    monkeypatch.setattr(voice, "Future", SimultaneousTimeout)
    monkeypatch.setattr(voice, "_render_neural_dutch_audio", render)
    text = "Deze drie schermen delen dezelfde herhaalde synthese."
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(voice.synthesize_neural_dutch_mp3, text)
        try:
            assert started.wait(3)
            followers = [pool.submit(voice.synthesize_neural_dutch_mp3, text) for _ in range(2)]
            assert retry_started.wait(3) and joining_retry.wait(3)
            for follower in followers:
                assert follower.result(timeout=3) == (b"x" * 300, "audio/mpeg")
        finally:
            release.set()
        assert first.result(timeout=3) == voice.synthesize_neural_dutch_mp3(text)
    assert len(calls) == len(requests) == 2


def test_stalled_local_attempts_do_not_spawn_per_screen_or_fall_back_to_cloud(tmp_path, monkeypatch):
    from unittest.mock import Mock

    service = _service(tmp_path)
    cloud = Mock()
    first, both, release = Event(), Event(), Event()
    calls = []
    def slow(*args):
        calls.append(True)
        (first if len(calls) == 1 else both).set()
        assert release.wait(5)
        return b"t" * 300, "audio/mpeg"

    monkeypatch.setattr(service, "_find_realtime_api_key", cloud)
    monkeypatch.setattr(voice, "_NEURAL_TTS_JOIN_TIMEOUT_S", .04)
    monkeypatch.setattr(voice, "_render_neural_dutch_audio", slow)
    text = "Beide lokale pogingen blijven even bezig."
    with ThreadPoolExecutor(max_workers=8) as pool:
        try:
            a = pool.submit(service.synthesize_living_speech, text)
            assert first.wait(2)
            b = pool.submit(service.synthesize_living_speech, text)
            assert both.wait(2)
            others = [pool.submit(service.synthesize_living_speech, text) for _ in range(6)]
            assert all(f.result(timeout=2) is None for f in others)
            cloud.assert_not_called()
        finally:
            release.set()
        assert a.result(timeout=2) == b.result(timeout=2) == service.synthesize_living_speech(text)
    assert len(calls) == 2
