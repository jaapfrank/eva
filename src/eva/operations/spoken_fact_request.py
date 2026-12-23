"""Recognize a single local Dutch fact question. Leave all other turns to Core."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import re


@dataclass(frozen=True)
class FactRequest:
    kind: str
    day: date | None = None
    focus: str = "summary"


# Strip only known discourse markers. Never search an arbitrary utterance for
# a question: the skipped part could change the place, negate it or ask for work.
_INTRO = re.compile(
    r"^(?:(?:hé|he|hey|hoi|hallo|oké|oke) (?:eva )?|eva |en |nou |zeg |"
    r"(?:bedankt|dank je(?: wel)?|dankjewel|gelukkig|prima|mooi|top|ok|uhm?|ehm?) |"
    r"inderdaad |dus |ja dat (?:kan|klopt) |(?:geef|vertel) (?:me|mij|ons) (?:nu |even )?(?=(?:het weer|de weers))|"
    r"ik ben (?:(?:eigenlijk|nu|even) )?(?:jou|je|eva) aan het (?:verbeteren|testen) |"
    r"(?:mijn|de) vraag is (?:eigenlijk )?|ik (?:wil|wilde) (?:alleen maar |even )?weten |"
    r"(?:kun|kan|wil|zou) (?:je|jij) (?:me |mij )?(?:even |eens )?(?:vertellen |zeggen )?|"
    r"(?:vertel|zeg) (?:me|mij) (?:even )?|weet (?:je|jij) (?:misschien )?(?=hoe|wat|welk|de hoeveelste))"
)
_TAIL = re.compile(r" (?:ben je er nog|alsjeblieft|alstublieft|precies|eigenlijk|eva|hier|nou)$")
_CLOCK = re.compile(
    r"(?:hoe ?laat (?:is het|het is|is 't|hebben we)|welke tijd is het|"
    r"(?:wat is (?:nu )?|geef (?:me )?)de (?:huidige |lokale |actuele )?tijd)"
    r"(?: (?:nu|dan|al|hier|op dit moment|nou|precies|eigenlijk)){0,4}"
)
_DATES = {
    "summary": r"(?:wat is (?:de )?(?:huidige )?datum|(?:de )?datum|welke datum (?:is het|het is|hebben we)|"
               r"(?:de )?hoeveelste (?:is het|zijn we)|wat is het voor (?:een )?datum)",
    "weekday": r"(?:(?:welke|wat voor(?: een)?) (?:week)?dag (?:van de week )?(?:is het|het is|hebben we)|"
               r"wat is het voor (?:een )?dag)",
    "week": r"(?:(?:in )?welke week (?:is het|zitten we|leven we)|welk weeknummer (?:is het|hebben we)|"
            r"(?:wat is )?(?:het )?(?:huidige )?weeknummer|de hoeveelste week is het)",
}
_WEATHER = {
    "summary": r"(?:(?:wat|hoe) (?:is|wordt) het weer|wat (?:is|wordt) het voor (?:een )?weer|"
               r"(?:wat voor(?: een)?|welk) weer (?:is het|wordt het|het wordt|het is|krijgen we|hebben we|gaat het worden)|"
               r"(?:wat|hoe) het weer (?:wordt|is)|wordt het (?:mooi|goed|slecht) weer|"
               r"(?:wat|hoe) gaat het weer worden|wat gaat het weer doen|hoe ziet het weer er uit|"
               r"hoe ziet het weer eruit|(?:wat is )?de weers(?:verwachting|voorspelling)|(?:wat is )?het weerbericht|"
               r"het weer|(?:check|controleer) het weer|kijk het weer (?:even )?na|"
               r"zoek het weer (?:even )?op|het weer (?:even )?(?:nakijken|opzoeken|checken|vertellen))",
    "temperature": r"(?:(?:hoe warm|hoe koud|hoe ?veel graden) (?:is|wordt) het|"
                   r"(?:wat|hoe hoog) (?:is|wordt) de (?:buiten)?temperatuur|de buitentemperatuur)",
    "rain": r"(?:regent het|gaat het (?:nog )?regenen|blijft het droog|wordt het droog|"
            r"(?:krijgen we|komt er|valt er) (?:nog )?regen)",
    "amount": r"hoe ?veel (?:millimeter )?(?:regen|neerslag) (?:valt er|krijgen we)",
    "chance": r"(?:hoe groot|wat) is de (?:kans op (?:regen|neerslag)|regenkans)",
    "wind": r"(?:(?:hoe hard |hoe sterk )?waait het|(?:hoe hard )?gaat het (?:hard )?waaien|"
            r"hoe ?veel wind (?:staat er|krijgen we)|staat er (?:veel )?wind|wat is de windkracht)",
}
_SHORT = {"wind": "wind", "windkracht": "wind", "regen": "rain", "neerslag": "rain",
          "temperatuur": "temperature", "hoeveel graden": "temperature"}
_DAYS = "maandag dinsdag woensdag donderdag vrijdag zaterdag zondag".split()
_OFFSETS = {"gisteren": -1, "vandaag": 0, "morgen": 1, "overmorgen": 2}
_WHEN = re.compile(r"\b(?:(?:voor|op) )?(" + "|".join([*_DAYS, *_OFFSETS, "nu", "op dit moment", "dan"]) + r")\b")


_INDOOR = re.compile(
    r"(?:(?:hoe warm|hoe koud|hoe ?veel graden) (?:is het|het is)|"
    r"(?:(?:wat|hoe hoog) is (?:nu )?)?(?:de )?(?:temperatuur|(?P<humidity>luchtvochtigheid))) "
    r"(?:(?:nu|op dit moment|hier) )?(?:in|op) (?:de |het )?"
    r"(?P<room>[^\W_]+(?:[ -][^\W_]+){0,3}?)(?: nu| op dit moment)?"
)


def _words(text: str) -> str:
    return " ".join(re.sub(r"[.,?!:…]", " ", text.casefold().replace("’", "'")).split())


def _question(words: str) -> str:
    for _ in range(5):
        clean = _TAIL.sub("", _INTRO.sub("", words))
        if clean == words:
            break
        words = clean
    return words


def indoor_measurement(text: str) -> re.Match[str] | None:
    """Recognize the complete request only. The preview has no access to devices."""
    if not text or len(text) > 240 or "\n" in text:
        return None
    # A sentence after the requested room must not become part of its name.
    if re.search(r"\b(?:in|op)\s+[^.,?!:…]+[.,?!:…]+\s*\w",
                 _TAIL.sub("", text.casefold().rstrip(".,?!:… "))):
        return None
    match = _INDOOR.fullmatch(_question(_words(text)))
    if match and not re.search(r"\b(?:en|niet|of|maar|morgen|gisteren)\b", match["room"]):
        return match
    return None


def parse_fact(text: str, today: date, *, previous: FactRequest | None = None) -> FactRequest | None:
    if not text or len(text) > 400:
        return None
    words = _words(text)
    prior_weather = previous if previous and previous.kind == "weather" else None
    if prior_weather and re.fullmatch(
        r"(?:het duurt (?:veel )?te lang )?je hoeft alleen (?:maar )?het weer "
        r"(?:na te kijken|te checken|op te zoeken)", words
    ):
        return prior_weather

    followup = words.startswith("en ")
    words = _question(words)
    if _CLOCK.fullmatch(words):
        return FactRequest("clock")

    # 'Van morgen' qualifies a forecast. Never drop a destination, condition or second request.
    words = re.sub(r"\b(weer|weersverwachting|weerbericht) van (?=vandaag\b|(?:over)?morgen\b)", r"\1 ", words)
    times = _WHEN.findall(words)
    if len(times) > 1:
        return None
    when = times[0] if times else ""
    words = " ".join(_WHEN.sub(" ", words).split())
    day = None
    if when == "dan":
        if not previous or previous.kind not in {"weather", "date"}:
            return None
        day = previous.day
    elif when in _DAYS:
        day = today + timedelta(days=(_DAYS.index(when) - today.weekday()) % 7)
    elif when in _OFFSETS:
        day = today + timedelta(days=_OFFSETS[when])

    if not words and (day or (followup and when == "nu")) and previous and when != "dan":
        if previous.kind == "date":
            return FactRequest("date", day or today, previous.focus)
        if prior_weather and when != "gisteren":
            return FactRequest("weather", day, previous.focus)
    if day is not None and words in {"welke datum is", "welke dag is", "wat voor dag is"}:
        words += " het"
    for focus, pattern in _DATES.items():
        if re.fullmatch(pattern, words):
            return FactRequest("date", day or today, focus)

    if when == "gisteren" or (when == "dan" and not prior_weather):
        return None
    words = re.sub(r" (?:voor|in|bij) (?:onze woonplaats|ons thuis|ons in de buurt|hier thuis|thuis)$", "", words)
    outdoor = "buiten" in words
    words = words.removesuffix(" thuis").removesuffix(" hier").removesuffix(" buiten")
    for focus, pattern in _WEATHER.items():
        if re.fullmatch(pattern, words):
            if focus == "temperature" and not (outdoor or day or prior_weather):
                return None  # An unqualified temperature can refer to the thermostat.
            if not when and prior_weather and (followup or (focus == "temperature" and not outdoor)):
                day = prior_weather.day
            if day is None and not when and (focus in {"amount", "chance"} or re.search(
                    r"\b(?:gaat|blijft|wordt|krijgen|komt|valt|weersverwachting|weersvoorspelling)\b", words)):
                day = today
            return FactRequest("weather", day, focus)
    if prior_weather or day:
        focus = _SHORT.get(words.removeprefix("de "))
        if focus:
            return FactRequest("weather", day if when or not prior_weather else prior_weather.day, focus)
        if words in {"weer", "weersverwachting"}:
            return FactRequest("weather", day)
    return None

def wall_followup(text: str, previous: FactRequest | None, today: date) -> tuple[str, FactRequest | None]:
    """Carry one public subject, never a speaker, transcript, station or result."""
    request = parse_fact(text, today)
    if request or not previous or previous.kind != "weather" or len(text) > 240:
        return text, request
    follow = parse_fact(text, today, previous=previous)
    words = " ".join(re.sub(r"[.,?!:…]", " ", text.casefold()).split())
    if not follow and re.fullmatch(
        r"(?:(?:maar|dan|nou|nee|ja|dus|even|kun je|wil je|kan je) )*"
        r"(?:zoek|kijk|controleer|check) (?:dat|dit|het)(?: (?:dan|nou|even|eens|zelf|toch|nog|een keer|"
        r"op|na|uit|in home assistant|via home assistant|bij home assistant|alsjeblieft))*", words
    ):
        follow = previous
    if not follow or follow.kind != "weather":
        return text, request
    topic = {"summary": "het weer", "temperature": "hoe warm is het buiten", "wind": "hoe hard waait het",
             "rain": "regent het", "chance": "wat is de regenkans", "amount": "hoeveel regen valt er"}[follow.focus]
    if follow.day:
        offset = (follow.day - today).days
        if not 0 <= offset < 7:
            return text, None
        topic += " " + (["vandaag", "morgen", "overmorgen"][offset] if offset <= 2 else _DAYS[follow.day.weekday()])
    if parse_fact(topic, today) != follow:
        return text, None
    return f"{text} [Opnieuw lezen uit Home Assistant: {topic}]", follow
