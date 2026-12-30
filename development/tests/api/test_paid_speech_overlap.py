"""Paid speech requires independent authorization even for identical simultaneous calls."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.operations import appliance_setup as setup
from eva.operations.voice_core_session import SpeechFallback


@pytest.mark.parametrize("fails", (False, True))
def test_late_primary_failures_share_a_finished_paid_attempt(monkeypatch, fails):
    service = object.__new__(setup.ApplianceSetupService)
    service._speech_fallback = SpeechFallback()
    state = {"realtime_voice": {"allow_paid_audio_api": True}}
    monkeypatch.setattr(service, "_load_state", lambda: state)
    credential = Mock(return_value=("", "fixture"))
    vault = SimpleNamespace(list_metadata=lambda: {"openai_realtime": {}},
                            use_secret_for_approved_device=credential)
    monkeypatch.setattr(service, "_integration_hub", lambda: SimpleNamespace(vault=vault))
    ready = Barrier(8, timeout=5)
    release = Event()
    calls = []

    def primary(*args, **kwargs):
        if ready.wait() != 0:
            assert release.wait(5)

    def pay(key, body):
        calls.append(key)
        if fails:
            raise TimeoutError
        return b"fixture", "audio/mpeg"

    monkeypatch.setattr(setup, "synthesize_neural_dutch_mp3", primary)
    monkeypatch.setattr(service._speech_fallback, "_paid_speech", pay)
    expected = None if fails else (b"fixture", "audio/mpeg")
    with ThreadPoolExecutor(8) as pool:
        try:
            from concurrent.futures import FIRST_COMPLETED, wait

            requests = [pool.submit(service.synthesize_living_speech, "Zelfde tekst.") for _ in range(8)]
            done, _ = wait(requests, timeout=5, return_when=FIRST_COMPLETED)
            assert len(done) == 1 and done.pop().result() == expected
        finally:
            release.set()
        assert all(f.result(timeout=3) == expected for f in requests)
    assert calls == ["fixture"] and credential.call_count == 8
    assert not service._speech_fallback._speech_groups

    monkeypatch.setattr(setup, "synthesize_neural_dutch_mp3", lambda *a, **k: None)
    state["realtime_voice"]["allow_paid_audio_api"] = False
    assert service.synthesize_living_speech("Zelfde tekst.") is None
    assert credential.call_count == 8 and calls == ["fixture"]
    state["realtime_voice"]["allow_paid_audio_api"] = True
    assert service.synthesize_living_speech("Zelfde tekst.") == expected
    assert calls == ["fixture", "fixture"] and not service._speech_fallback._speech_groups


def test_pending_payment_does_not_authorize_another_caller_or_language(monkeypatch):
    speech = SpeechFallback()
    started, release = Event(), Event()
    calls = []

    def pay(key, body):
        calls.append(key)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        return key.encode(), "audio/mpeg"

    def run(key, text="Hallo.", language="nl-NL"):
        return speech.synthesize(text, setup.resolve_language_profile(language),
                                 lambda *a, **k: None, lambda kind: key)

    monkeypatch.setattr(speech, "_paid_speech", pay)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(run, "a")
        try:
            assert started.wait(3)
            assert run(None) is None
            assert run("b") == (b"b", "audio/mpeg")
            assert run("a", text="Andere tekst.") == (b"a", "audio/mpeg")
            assert run("a", language="de-DE") == (b"a", "audio/mpeg")
        finally:
            release.set()
        assert first.result(timeout=3) == (b"a", "audio/mpeg")
    assert calls == ["a", "b", "a", "a"] and not speech._speech_groups
