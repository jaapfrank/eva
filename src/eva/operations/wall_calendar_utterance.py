"""Classify and transcribe the same short recording, without retaining its audio.

The caller supplies evidence from an authenticated, current recording turn.
Recognition here identifies the likely audience; it never authenticates an
owner or grants access to a private source.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
import unicodedata

from eva.operations.wall_calendar_read import WallCalendarCoverage, read_wall_calendar_day

_MIN_PCM = 6400
_MAX_PCM = 160000
_MAX_TEXT = 600


@dataclass(frozen=True)
class WallCalendarUtterance:
    member_id: str
    transcript: str


def recognize_wall_calendar_utterance(
    recording: str,
    *,
    check_turn: Callable[[], bool],
    match_pcm: Callable[[bytes], Mapping[str, object]],
    transcribe_pcm_b64: Callable[[str], Mapping[str, object]],
) -> WallCalendarUtterance | None:
    """Combine independent local recognizers using exactly the same 16 kHz PCM."""
    if len(recording) > ((_MAX_PCM + 2) // 3) * 4 or not check_turn():
        return None
    try:
        pcm = base64.b64decode(recording, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not _MIN_PCM <= len(pcm) <= _MAX_PCM or len(pcm) % 2:
        return None
    match = match_pcm(pcm)
    member = match.get("member_id")
    if match.get("status") != "household_voice_candidate" or not isinstance(member, str) or not member:
        return None
    if not check_turn():
        return None
    result = transcribe_pcm_b64(base64.b64encode(pcm).decode("ascii"))
    text = result.get("transcript")
    if not check_turn() or result.get("ok") is not True or not isinstance(text, str):
        return None
    clean = " ".join(unicodedata.normalize("NFC", text).split())
    if not 1 <= len(clean) <= _MAX_TEXT or any(unicodedata.category(c).startswith("C") for c in clean):
        return None
    return WallCalendarUtterance(member, clean)


def run_recorded_wall_calendar(
    recording: str,
    *,
    check_turn: Callable[[], bool],
    match_pcm: Callable[[bytes], Mapping[str, object]],
    transcribe_pcm_b64: Callable[[str], Mapping[str, object]],
    select_day: Callable[[str], date | None],
    read_board: Callable[[WallCalendarCoverage], Mapping[str, object]],
) -> dict[str, object] | None:
    """Let the model select a day using only the verified recording's text.

    The caller must own the current recording and the board scope. This
    operation never exposes a private calendar or supplies a principal to Core.
    A non-calendar request, an unrecognized voice or a retired turn returns no
    result and leaves ordinary guest handling available to the transport.
    """
    speech = recognize_wall_calendar_utterance(
        recording, check_turn=check_turn, match_pcm=match_pcm,
        transcribe_pcm_b64=transcribe_pcm_b64,
    )
    if speech is None or not check_turn():
        return None
    day = select_day(speech.transcript)
    if type(day) is not date or not check_turn():
        return None
    result = read_wall_calendar_day(read_board, day=day, check_turn=check_turn)
    return result if check_turn() else None
