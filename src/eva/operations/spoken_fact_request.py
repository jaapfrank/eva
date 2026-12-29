"""Public speech facts. The host supplies the exact local date and Unicode case folding."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from eva.adapters.local_tokenizer import native_text


@dataclass(frozen=True)
class FactRequest:
    kind: str
    day: date | None = None
    focus: str = "summary"


_Offset = tuple[str, int | None, str]


def _offset(previous: FactRequest | None, today: date) -> _Offset | None:
    if previous is None:
        return None
    return previous.kind, (previous.day - today).days if previous.day else None, previous.focus


def from_offset(request: _Offset | None, today: date) -> FactRequest | None:
    if request is None:
        return None
    kind, offset, focus = request
    return FactRequest(kind, today + timedelta(days=offset) if offset is not None else None, focus)


def indoor_measurement(text: str) -> dict[str, str | None] | None:
    if not text or len(text) > 240:
        return None
    match = native_text().voice_room(text.casefold())
    return {"room": match[0], "humidity": match[1]} if match else None


def parse_fact(text: str, today: date, *, previous: FactRequest | None = None) -> FactRequest | None:
    if not text or len(text) > 400:
        return None
    return from_offset(native_text().voice_fact(text.casefold(), today.weekday(), _offset(previous, today)), today)


def wall_followup(text: str, previous: FactRequest | None, today: date) -> tuple[str, FactRequest | None]:
    """Carry one public subject, never a speaker, transcript, station or result."""
    if not text or len(text) > 400:
        return text, None
    result, topic = native_text().voice_followup(text.casefold(), today.weekday(), len(text) <= 240, _offset(previous, today))
    return (f"{text} [Opnieuw lezen uit Home Assistant: {topic}]" if topic else text), from_offset(result, today)
