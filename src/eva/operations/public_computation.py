"""Side-effect-free computation shared by Core and the transient speech preview."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from eva.adapters.local_tokenizer import native_text
from eva.application.cron_schedule import configured_timezone
from eva.operations.spoken_fact_request import ReadPlan, read_plan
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
    return classify_public(text, zone)[0]


def preview_public(text: str, *, zone: str | None = None) -> tuple[str | None, bool]:
    """A preview may warm speech. Only the admitted turn can authorize playback."""
    answer, plan = classify_public(text, zone)
    if not answer:
        # Match the final route when a conversion is also general knowledge.
        answer = native_text().public_knowledge(text)
    return answer, bool(answer or (plan and (plan.fact or plan.indoor)))


def classify_public(text: str, zone: str | None = None) -> tuple[str | None, ReadPlan | None]:
    """The final turn and the preview classify independently. The final plan is turn-local."""
    if not text or len(text) > 240 or "\n" in text:
        return None, None
    if number := spoken_numbers(text):
        return number, None
    if len(text.split()) < 2:
        return None, None
    try:
        now = datetime.now(ZoneInfo(zone) if zone else configured_timezone(fallback="UTC"))
        plan = read_plan(text, now)
    except (ValueError, KeyError, OSError, OverflowError):
        return None, None
    req = plan.fact
    if req and req.kind == "clock":
        minutes = " " + _spoken(now.minute) if now.minute else ""
        return f"Het is {_spoken(now.hour)} uur{minutes}.", plan
    if req and req.kind == "date":
        from eva.operations.spoken_facts import _calendar
        return _calendar(req, now.date()), plan
    return None, plan
