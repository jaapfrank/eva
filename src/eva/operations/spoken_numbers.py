"""Small, completely specified spoken computations. No expression evaluation."""
from __future__ import annotations

from decimal import Decimal
import re

_VALUE = r"-?\d{1,8}(?:,\d{1,4})?"
_UNIT = {
    "seconde": ("time", 1, "seconden"), "minuut": ("time", 60, "minuten"),
    "uur": ("time", 3600, "uur"), "dag": ("time", 86400, "dagen"),
    "millimeter": ("length", 1, "millimeter"), "centimeter": ("length", 10, "centimeter"),
    "meter": ("length", 1000, "meter"), "kilometer": ("length", 1000000, "kilometer"),
    "gram": ("mass", 1, "gram"), "kilo": ("mass", 1000, "kilo"),
    "kilogram": ("mass", 1000, "kilogram"), "liter": ("volume", 1000, "liter"),
    "milliliter": ("volume", 1, "milliliter"),
}
_NAMES = {word: unit for unit, (_, _, plural) in _UNIT.items() for word in (unit, plural)}
_NAMES.update(mm="millimeter", cm="centimeter", m="meter", km="kilometer", kg="kilogram", ml="milliliter")
_ARITHMETIC = re.compile(
    rf"(?:hoe ?veel is |wat is |bereken )?({_VALUE}) *(plus|min|keer|maal|gedeeld door|procent van|% van|[+×*/-]) *({_VALUE})"
)
_CONVERT = re.compile(
    rf"(?:hoe ?veel )?([a-z]+) (?:is|zijn|zit er in|zitten er in) ({_VALUE}) ([a-z]+)"
)
_IN = re.compile(rf"(?:hoe ?veel is |wat is )?({_VALUE}) ([a-z]+) (?:in|naar) ([a-z]+)")


def _decimal(value):
    return Decimal(value.replace(",", "."))


def _answer(value, unit=""):
    rounded = round(value, 5)
    if value and not rounded:
        return None
    qualifier = "ongeveer " if value != rounded else ""
    spoken = format(rounded, "f").rstrip("0").rstrip(".").replace(".", ",")
    if unit:
        name = unit if abs(rounded) == 1 else _UNIT[unit][2]
        return f"Dat is {qualifier}{spoken} {name}."
    return f"Dat is {qualifier}{spoken}."


def dashboard_number(text: str) -> str | None:
    """A standalone calculation may opt out of tool use and storage."""
    if len(text) > 280 or not any(c.isdigit() for c in text):
        return None
    return spoken_numbers(re.sub(
        r"[.?!,] (?:gebruik geen (?:hulpmiddelen|tools)(?: en sla niets op)?|sla niets op)[.!]?$",
        "", text.casefold(),
    ))


def spoken_numbers(text: str) -> str | None:
    words = " ".join(text.casefold().rstrip("?! .").split())
    # Only an explicit answer format can follow a single calculation.
    expression, numeric_only = re.subn(
        r"[?.,!]? (?:antwoord (?:met )?|geef )?alleen (?:het )?(?:getal|antwoord)$", "", words
    )
    if match := _ARITHMETIC.fullmatch(expression):
        a, op, b = match.groups()
        if op in ("-", "/") and words.startswith(a):
            return None  # Bare dates and scores aren't calculation requests.
        left, right = _decimal(a), _decimal(b)
        if op in ("keer", "maal", "×", "*"):
            value = left * right
        elif op in ("plus", "+"):
            value = left + right
        elif op in ("min", "-"):
            value = left - right
        elif op in ("gedeeld door", "/"):
            if not right:
                return None
            value = left / right
        else:
            value = left * right / 100
        answer = _answer(value)
        if numeric_only and answer and "ongeveer" not in answer:
            return answer.removeprefix("Dat is ").removesuffix(".")
        return answer
    if match := _CONVERT.fullmatch(words):
        target, number, source = match.groups()
    elif match := _IN.fullmatch(words):
        number, source, target = match.groups()
    else:
        return None
    if source not in _NAMES or target not in _NAMES:
        return None
    src, dest = _NAMES[source], _NAMES[target]
    if _UNIT[src][0] != _UNIT[dest][0]:
        return None
    return _answer(_decimal(number) * _UNIT[src][1] / _UNIT[dest][1], dest)
