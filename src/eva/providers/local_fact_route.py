"""Model-selected local fact, with the time and source fixed by the host."""
from __future__ import annotations

from datetime import date, datetime
import os
import re
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict, ConversationTurn,
)
from eva.application.direct_contact import current_utterance
from eva.operations.spoken_fact_request import FactRequest, _WHEN, parse_fact
from eva.operations.spoken_facts import _calendar, _weather

if TYPE_CHECKING:
    from eva.providers.smart_home_fast_actions import SmartHomeFastActions


TARGETS = ("clock", "date", "weekday", "week", "weather", "temperature", "rain", "wind", "chance", "amount")
_OPERATION = "read_local_fact"

# The model chooses the meaning, not a city, hour, service or action. Limit
# unknown wording to the vocabulary of one supported source. Word order is free.
_CLOCK = set("tijd tijdstip klok laat hoelaat uur".split())
_DATE = set("datum kalender kalenderdag dag weekdag week weeknummer hoeveelste".split())
_TEMP = set("graden temperatuur warm koud fris heet kwik thermometer buitentemperatuur".split())
_WIND = set("wind windkracht windrichting windsnelheid waait waaien blaast winderig".split())
_RAIN = set("regen regenen regent regenachtig neerslag regenkans neerslagkans buien bui nat droog millimeter".split())
_WEATHER = _TEMP | _WIND | _RAIN | set("""
weer weerbeeld weerbericht weersbericht weersverwachting weersvoorspelling weersomstandigheden
weergoden buitenlucht lucht wolken bewolkt bewolking zon zonnetje zonnig
""".split())
_DAILY = set("""
gaat gaan zal zullen wordt worden blijft krijgen komt valt verwacht verwachten voorspelt voorspellen
voorspeld voorspelling voorspellingen verwachting weersverwachting weersvoorspelling
""".split())
_WORDS = _CLOCK | _DATE | _WEATHER | _DAILY | set("""
wat hoe hoeveel welke welk de het een is zijn hebben we wij zit zitten hier thuis
momenteel precies actueel actuele huidige lokaal lokale eigenlijk er eruit uit
ziet staat geeft doet zegt zeggen leest wijst meldt melden toont schijnt op voor met van aan volgens
buiten veel weinig groot hoog laag snel sterk hard krachtig mooi goed slecht nog ongeveer celsius ons kans
""".split())
_QUESTION = re.compile(
    r"^(?:wat|hoe|hoeveel|welke?|hoelaat|de hoeveelste|is|wordt|blijft|regent|waait|"
    r"gaat|komt|krijgen|valt|staat|schijnt|zal|hebben|verwachten|in welke week) "
)


def question_key(text: str) -> str | None:
    if not text or len(text) > 200:
        return None
    words = " ".join(text.casefold().split()).removesuffix("?").removesuffix(".").rstrip()
    words = re.sub(r"^(?:(?:hé|hey|hoi) )?eva,? ", "", words)
    if not _QUESTION.match(words) or re.search(r" (?:wat|hoe|hoeveel|welke?) ", words.removeprefix("in ")):
        return None
    times = list(_WHEN.finditer(words))
    if len(times) > 1 or (times and times[0][1] == "dan"):
        return None
    when = times[0][1] if times else ""
    tokens = set(_WHEN.sub(" ", words.removeprefix("in ")).split())
    if not tokens <= _WORDS or sum(bool(tokens & topic) for topic in (_CLOCK, _DATE, _WEATHER)) != 1:
        return None
    if "aan" in tokens and tokens & _WEATHER and not tokens & _TEMP:
        return None
    relative = when not in {"", "nu", "op dit moment"}
    if relative and (tokens & _CLOCK or (when == "gisteren" and tokens & _WEATHER)):
        return None
    if not relative and tokens & _TEMP and not tokens & ({"buiten", "buitentemperatuur"} | (_WEATHER - _TEMP)):
        return None  # The temperature of a room is a separate operation.
    # Only the day *type* enters the key. Resolve the real date again at read time.
    known = parse_fact(words, date.today())
    if known is not None:
        return f"{known.kind}:{known.focus}:{'day' if known.day else 'current'}"
    if relative:
        return words[:times[0].start(1)] + "{day}" + words[times[0].end(1):]
    return words


def _request(words: str, target: str, today: date) -> FactRequest | None:
    known = parse_fact(words, today)
    if known is not None:
        code = known.kind if known.focus == "summary" else known.focus
        return known if code == target else None
    tokens = set(words.split())
    when = _WHEN.search(words)
    day = None
    if when and when[1] not in {"nu", "op dit moment"}:
        relative = parse_fact(when[1], today, previous=FactRequest("date", today))
        if not relative:
            return None
        day = relative.day
    if tokens & _CLOCK:
        return FactRequest("clock") if target == "clock" else None
    if tokens & _DATE:
        if target not in {"date", "weekday", "week"}:
            return None
        return FactRequest("date", day or today, "summary" if target == "date" else target)
    # An unfamiliar question must still support the selected physical quantity.
    if (target in {"clock", "date", "week", "weekday"}
            or bool(tokens & _WIND) != (target == "wind")
            or bool(tokens & _TEMP) != (target == "temperature")
            or bool(tokens & _RAIN) != (target in {"rain", "amount", "chance"})):
        return None
    if not when and (target in {"amount", "chance"} or tokens & _DAILY):
        day = today
    return FactRequest("weather", day, "summary" if target == "weather" else target)


class _Station:
    """Bind the existing speech weather reader to this provider's authorized connection."""
    def __init__(self, provider: SmartHomeFastActions):
        self.provider = provider

    def _ha_connection_params(self):
        settings = self.provider._ha
        return (settings.endpoint_url, settings.credential, False) if settings else None

    def _fetch_ha_states(self, url, token):
        catalog = getattr(self.provider._device_context, "catalog", None)
        try:
            rows = catalog("weather", timeout=0.05) if callable(catalog) else None
        except (ConversationConflict, WorkInterrupted):
            raise
        except (OSError, RuntimeError):
            rows = None
        if not isinstance(rows, list) or not rows or any(
                not str(r.get("entity_id", "")).startswith("weather.") for r in rows):
            rows = self.provider._fetch_states()
        check_cancellation()
        return rows


def read_fact(provider: SmartHomeFastActions, turn: ConversationTurn,
              call: ConversationActionCall) -> ConversationActionReceipt:
    from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE

    unavailable = ConversationActionReceipt(call, {"status": "unavailable", "action_admitted": False,
                                                    "operation": _OPERATION})
    args = {k: v for k, v in call.arguments.items() if v is not None}
    target = args.get("target")
    text = current_utterance(turn.text)
    if (call.name != SMART_HOME_LIVE.name or not isinstance(target, str) or target not in TARGETS
            or args != {"operation": _OPERATION, "target": target}
            or any(getattr(turn, field, None) is not None
                   for field in ("media_context", "reply_context", "project_id", "observation_binding"))
            or not question_key(text) or not provider.available_for(turn)):
        return unavailable
    try:
        check_cancellation()
        now = datetime.now(ZoneInfo(os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC")))
        req = _request(" ".join(text.casefold().split()).rstrip("?."), target, now.date())
        if not req:
            return unavailable
        if req.kind == "clock":
            answer = f"Het is nu {now:%H:%M}."
        elif req.kind == "date":
            answer = _calendar(req, now.date())
        else:
            answer = _weather(_Station(provider), req, now)
        check_cancellation()
    except (WorkInterrupted, ConversationConflict):
        raise
    except (LookupError, ValueError, TypeError, OSError, RuntimeError, OverflowError):
        return unavailable
    if not isinstance(answer, str) or not answer:
        return unavailable
    return ConversationActionReceipt(call, {"status": "verified", "completeness": "complete",
                                            "operation": _OPERATION, "answer": answer})
