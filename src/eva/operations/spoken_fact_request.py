"""Public speech facts. The host supplies the exact local date and Unicode case folding."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import NamedTuple, NotRequired, TypedDict

from eva.adapters.local_tokenizer import native_text


@dataclass(frozen=True)
class FactRequest:
    kind: str
    day: date | None = None
    focus: str = "summary"


WALL_TOPIC = " [Opnieuw lezen uit Home Assistant: "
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


class IndoorMeasurement(TypedDict):
    room: str
    humidity: str | None
    rooms: NotRequired[list[str]]
    compare: NotRequired[str]


def indoor_measurement(text: str) -> IndoorMeasurement | None:
    if not text or len(text) > 240:
        return None
    match = native_text().voice_room(text.casefold())
    if not match:
        return None
    question: IndoorMeasurement = {"room": match[0], "humidity": match[1]}
    if len(match) == 4:
        question["rooms"], question["compare"] = match[2], match[3]
    return question


def parse_fact(text: str, today: date, *, previous: FactRequest | None = None) -> FactRequest | None:
    if not text or len(text) > 400:
        return None
    return from_offset(native_text().voice_fact(text.casefold(), today.weekday(), _offset(previous, today)), today)


def wall_followup(text: str, previous: FactRequest | None, today: date) -> tuple[str, FactRequest | None]:
    """Carry one public subject, never a speaker, transcript, station or result."""
    if not text or len(text) > 400:
        return text, None
    result, topic = native_text().voice_followup(text.casefold(), today.weekday(), len(text) <= 240, _offset(previous, today))
    return (f"{text}{WALL_TOPIC}{topic}]" if topic else text), from_offset(result, today)


class PublicFacts(NamedTuple):
    """A turn-local interpretation. No access rights, provider data or prior speaker."""
    words: str
    today: date
    zone: tzinfo | None
    request: FactRequest | None
    indoor: IndoorMeasurement | None

    @property
    def needs_room(self) -> bool:
        return (self.indoor is not None or (self.request is not None and self.request.kind == "weather")
                or WALL_TOPIC in self.words)


def select_facts(words: str, now: datetime) -> PublicFacts:
    today = now.date()
    request = parse_fact(words, today)
    return PublicFacts(words, today, now.tzinfo, request, None if request else indoor_measurement(words))
