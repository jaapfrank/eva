import base64

import pytest

from eva.operations.wall_calendar_utterance import (
    WallCalendarUtterance,
    recognize_wall_calendar_utterance,
)

PCM = b"\x00\x00\x01\x00" * 2500
RECORDING = base64.b64encode(PCM).decode("ascii")
QUESTION = "Welke afspraken heb ik overmorgen?"


@pytest.mark.parametrize("retire_at", [None, "before", "match", "transcribe"])
def test_match_and_transcript_use_same_recording_and_current_turn(retire_at):
    live = retire_at != "before"
    steps = []

    def match(pcm):
        nonlocal live
        steps.append("match")
        assert pcm == PCM
        if retire_at == "match":
            live = False
        return {"status": "household_voice_candidate", "member_id": "an-enrolled-member"}

    def transcribe(recording):
        nonlocal live
        steps.append("transcribe")
        assert base64.b64decode(recording, validate=True) == PCM
        if retire_at == "transcribe":
            live = False
        return {"ok": True, "transcript": QUESTION}

    result = recognize_wall_calendar_utterance(
        RECORDING, check_turn=lambda: live, match_pcm=match, transcribe_pcm_b64=transcribe,
    )
    if retire_at is None:
        assert result == WallCalendarUtterance("an-enrolled-member", QUESTION)
    else:
        assert result is None
        if retire_at == "before":
            assert not steps
        if retire_at == "match":
            assert steps == ["match"]


@pytest.mark.parametrize("recording", ["", "AA!!", "A" * 350000])
def test_bad_input_never_reaches_recognizers(recording):
    assert recognize_wall_calendar_utterance(
        recording, check_turn=lambda: True, match_pcm=lambda _: pytest.fail("invalid audio"),
        transcribe_pcm_b64=lambda _: pytest.fail("invalid audio"),
    ) is None


def test_unknown_voice_is_not_transcribed_for_spoken_scope():
    assert recognize_wall_calendar_utterance(
        RECORDING, check_turn=lambda: True,
        match_pcm=lambda _: {"status": "unknown_voice", "member_id": "ignore-this-hint"},
        transcribe_pcm_b64=lambda _: pytest.fail("no audience hint accepted"),
    ) is None


@pytest.mark.parametrize("retire_at", [None, "semantic", "source"])
def test_scoped_model_selects_day_from_same_recording_towards_single_source(retire_at):
    from datetime import date

    from eva.operations.wall_calendar_utterance import run_recorded_wall_calendar

    day = date(2026, 12, 10)
    calls = []
    live = True

    def select_day(text):
        nonlocal live
        assert text == QUESTION
        calls.append("model")
        if retire_at == "semantic":
            live = False
        return day

    def read_board(coverage):
        nonlocal live
        calls.append("board")
        coverage.sources = coverage.complete_sources = 1
        coverage.first = coverage.last = day
        if retire_at == "source":
            live = False
        return {"config": {"widgets": [{"type": "calendar", "enabled": True}]},
                "home_assistant": {"connected": True},
                "events": [{"source": "home_assistant", "title": "Synthetic",
                            "date": day.isoformat(), "all_day": True,
                            "note": "Never speak this"}]}

    result = run_recorded_wall_calendar(
        RECORDING, check_turn=lambda: live,
        match_pcm=lambda _: {"status": "household_voice_candidate", "member_id": "member"},
        transcribe_pcm_b64=lambda _: {"ok": True, "transcript": QUESTION},
        select_day=select_day, read_board=read_board,
    )
    if retire_at is None:
        assert result is not None
        assert result["events"] == [{"title": "Synthetic", "all_day": True}]
    else:
        assert result is None
    assert calls == (["model"] if retire_at == "semantic" else ["model", "board"])
