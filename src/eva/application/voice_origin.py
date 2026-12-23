"""Transient device context for one admitted turn. Never a source of authority."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import re
from typing import Any


@dataclass(frozen=True, slots=True)
class VoiceOrigin:
    device: str
    room: str | None

    def cue(self) -> str:
        location = (f"De ingestelde ruimte is {self.room!r}. 'Hier' verwijst naar deze ruimte."
                    if self.room else "Ruimte onbekend. Vraag bij een plaatsgebonden opdracht welke ruimte.")
        return ("Je spreekt via een microfoon en luidspreker zonder scherm. " + location +
                " Antwoord op hetzelfde apparaat. Dit bewijst geen identiteit of aanwezigheid elders.")


_CURRENT: ContextVar[tuple[str, VoiceOrigin] | None] = ContextVar("eva_voice_origin", default=None)


def resolve(reader: Any, satellite: str, device: str) -> VoiceOrigin:
    room = reader(satellite, device) if callable(reader) else None
    if not isinstance(room, str) or not re.fullmatch(r"[\w -]{1,40}", room.strip()):
        room = None
    return VoiceOrigin(device, room.strip() if room else None)


@contextmanager
def origin_scope(turn: Any, origin: VoiceOrigin | None) -> Iterator[None]:
    token = _CURRENT.set((turn.message_id, origin) if origin else None)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current_origin(turn: Any) -> VoiceOrigin | None:
    binding = _CURRENT.get()
    return binding[1] if binding and binding[0] == turn.message_id else None


def origin_cue(turn: Any) -> tuple[str, ...]:
    origin = current_origin(turn)
    return (origin.cue(),) if origin else ()
