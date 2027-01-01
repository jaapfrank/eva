"""Public speech facts. The host supplies the exact local date and Unicode case folding."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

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


@dataclass(frozen=True)
class ReadPlan:
    """One local interpretation, valid only for this utterance and local day."""
    text: str
    now: datetime
    fact: FactRequest | None
    indoor: dict[str, str | None] | None
    action: str | None


def read_plan(text: str, now: datetime) -> ReadPlan:
    fact, room, action = native_text().voice_read(text, now.weekday())
    indoor = {"room": room[0], "humidity": room[1]} if room else None
    return ReadPlan(text, now, from_offset(fact, now.date()), indoor, action)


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
