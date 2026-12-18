"""Side-effect-free computation shared by Core and the transient speech preview."""
from __future__ import annotations

from datetime import datetime
import os
from zoneinfo import ZoneInfo

from eva.operations.spoken_fact_request import parse_fact
from eva.operations.spoken_numbers import spoken_numbers


_ONES = "nul een twee drie vier vijf zes zeven acht negen tien elf twaalf dertien veertien vijftien zestien zeventien achttien negentien".split()
_TENS = "nul tien twintig dertig veertig vijftig zestig zeventig tachtig negentig".split()


def _spoken(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    if not ones:
        return _TENS[tens]
    return _ONES[ones] + ("ën" if ones in (2, 3) else "en") + _TENS[tens]


def compute_public(text: str, *, zone: str | None = None) -> str | None:
    """No conversation, speaker, network, model, tools or write access."""
    if not text or len(text) > 240 or "\n" in text:
        return None
    if number := spoken_numbers(text):
        return number
    if len(text.split()) < 2:
        return None
    try:
        now = datetime.now(ZoneInfo(zone or os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC")))
    except (ValueError, KeyError, OSError):
        return None
    req = parse_fact(text, now.date())
    if not req:
        return None
    if req.kind == "clock":
        minutes = " " + _spoken(now.minute) if now.minute else ""
        return f"Het is {_spoken(now.hour)} uur{minutes}."
    if req.kind == "date":
        from eva.operations.spoken_facts import _calendar
        return _calendar(req, now.date())
    return None
