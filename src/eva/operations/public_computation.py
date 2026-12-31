"""Side-effect-free computation shared by Core and the transient speech preview."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from eva.adapters.local_tokenizer import native_text
from eva.application.cron_schedule import configured_timezone
from eva.operations.spoken_fact_request import indoor_measurement, parse_fact
from eva.operations.spoken_numbers import spoken_numbers

_ONES = ["nul", "een", "twee", "drie", "vier", "vijf", "zes", "zeven", "acht", "negen",
         "tien", "elf", "twaalf", "dertien", "veertien", "vijftien", "zestien", "zeventien", "achttien", "negentien"]
_TENS = ["nul", "tien", "twintig", "dertig", "veertig", "vijftig", "zestig", "zeventig", "tachtig", "negentig"]


def _spoken(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    if not ones:
        return _TENS[tens]
    return _ONES[ones] + ("ën" if ones in (2, 3) else "en") + _TENS[tens]


def _today() -> date:
    return datetime.now(configured_timezone(fallback="UTC")).date()


def calendar_answer(text: str, recent: tuple) -> str | None:
    """Only for admitted calendar questions with their selected conversation context."""
    return native_text().voice_calendar(text, recent, _today)


def compute_public(text: str, *, zone: str | None = None) -> str | None:
    return _computation(text, zone)[0]


def preview_public(text: str, *, zone: str | None = None) -> tuple[str | None, bool]:
    """A preview may warm speech. Only the admitted turn can authorize playback."""
    if answer := native_text().public_knowledge(text):
        return answer, True
    return _computation(text, zone)


def _computation(text: str, zone: str | None) -> tuple[str | None, bool]:
    if not text or len(text) > 240 or "\n" in text:
        return None, False
    if number := spoken_numbers(text):
        return number, True
    if len(text.split()) < 2:
        return None, False
    try:
        now = datetime.now(ZoneInfo(zone) if zone else configured_timezone(fallback="UTC"))
    except (ValueError, KeyError, OSError):
        return None, False
    req = parse_fact(text, now.date())
    if not req:
        return None, indoor_measurement(text) is not None
    if req.kind == "clock":
        minutes = " " + _spoken(now.minute) if now.minute else ""
        return f"Het is {_spoken(now.hour)} uur{minutes}.", True
    if req.kind == "date":
        from eva.operations.spoken_facts import _calendar
        return _calendar(req, now.date()), True
    return None, True
