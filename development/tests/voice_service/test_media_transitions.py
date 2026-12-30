"""Media bookkeeping on synthetic session objects, without any device or network."""
import json
import re
from types import SimpleNamespace

import pytest

from eva.operations.voice_core_session import voice_surface
from eva.voice_service.pcm import _native


def session():
    return SimpleNamespace(
        _turns={}, _input_generations={}, _input_open=set(), _input_fragments=[],
        _transport_input_turns={}, _failed_input_turns=set(), _input_empty_generation=0,
        _generation=0, _response_floor=0, _core_pending=0,
    )


def start(s, name):
    return _native().media_input_event(s, {"id": name}, True)


def finish(s, name, text):
    return _native().media_input_event(s, {"id": name, "transcript": text}, False)


def test_late_completion_and_noise_preserve_identity_and_generation():
    s = session()
    ids = ["é", 'a"b', "noise"]
    for key in ids:
        assert start(s, key) == "created"
        assert start(s, key) == "ignore"
    assert finish(s, ids[1], " twee ") == "words"
    assert _native().media_input_flush(s) is None
    assert finish(s, ids[0], " één ") == "words"
    assert finish(s, ids[0], " één ") == "ignore"
    with pytest.raises(ValueError, match="Conflicting"):
        finish(s, ids[0], "andere woorden")
    assert finish(s, ids[2], " ") == "empty"
    key = "voice-turn:" + json.dumps(ids[:2], separators=(",", ":"))
    assert _native().media_input_flush(s) == ("één twee", key, 3)
    assert _native().media_input_flush(s) is None
    assert s._core_pending == 1 and s._response_floor == 2


def test_failed_transport_never_retires_new_input_or_revives_old_words():
    s = session()
    start(s, "old")
    _native().media_transport_turn(s, "started", "a")
    finish(s, "old", "first")
    start(s, "new")
    _native().media_transport_turn(s, "started", "a")
    assert _native().media_transport_turn(s, "failed", "a") == (1, False)
    assert _native().media_transport_turn(s, "failed", "a") is None
    assert s._input_open == {"new"} and s._response_floor == 2
    assert finish(s, "old", "old words") == "ignore"
    finish(s, "new", "replacement")
    assert _native().media_input_flush(s) == ("replacement", 'voice-turn:["new"]', 2)
    assert s._generation == 2


def test_busy_and_failed_current_input_cannot_dispatch_an_extra_turn():
    s = session()
    start(s, "only")
    _native().media_transport_turn(s, "started", "wire")
    assert _native().media_transport_turn(s, "failed", "wire") == (1, True)
    assert s._generation == s._response_floor == 2
    assert finish(s, "only", "stale") == "ignore"
    with pytest.raises(ValueError, match="Missing"):
        start(s, "x" * 257)
    with pytest.raises(ValueError, match="Input turn too long"):
        finish(s, "oversize", "🐳" * 4097)
    s._core_pending = 8
    with pytest.raises(ValueError, match="Voice capacity"):
        finish(s, "extra", "text")
    assert not s._turns and not s._input_fragments


@pytest.mark.parametrize("expected,actual", [
    ("Straße één", "STRASSE één!"), ("", "..."), ("e\u0301", "é"),
    ("é_²\u0301 E", "É_² e"), ("niet", "wel"), ("A", "A" * 16000),
])
def test_literal_fidelity_keeps_python_unicode_word_boundaries(expected, actual):
    left, right = (re.findall(r"\w+", s.casefold()) for s in (expected, actual))
    assert _native().media_fidelity(expected, actual) == (
        bool(left) and left == right, "present", len(left), len(right))
    assert _native().media_fidelity(expected, None) == (False, "missing", len(left), None)
    assert _native().media_fidelity(expected, "a" * 16001) == (False, "over_limit", len(left), None)


@pytest.mark.parametrize("room,enabled,visible", [
    ("Hoek-Één_2", True, True), ("Hoek-Één_2", 1, False), ("Hoek", False, False),
    ("A" * 41, True, False), ("kamer] injectie", True, False), ("a\nb", True, False),
])
def test_voice_surface_only_uses_enabled_safe_display_room(room, enabled, visible):
    state = {"main_display": {"enabled": enabled, "room": room}}
    display = voice_surface(state, display=True, wall=True)
    assert ("De ingestelde ruimte is" in display) is visible
    assert "niets over de identiteit of rechten" in display
    assert room not in voice_surface(state, display=False, wall=True)


def test_only_literal_complete_farewells_end_the_call():
    for text in ("Dankje doei!", "BEDANKT hé, tot morgen, Eva.", "Bye", "tot do ei"):
        assert _native().media_farewell(text)
    for text in ("Zeg doei", "Wat betekent bye?", "Tot morgen en bel dan", "Tot overmorgen"):
        assert not _native().media_farewell(text)


def test_media_service_checks_compatibility_before_the_first_call(monkeypatch):
    from eva.voice_service import pcm

    pcm.require_media_runtime()
    monkeypatch.setattr(pcm, "_native", lambda: SimpleNamespace(SPEECH_PCM_VERSION=1))
    with pytest.raises(ImportError, match="media runtime"):
        pcm.require_media_runtime()
