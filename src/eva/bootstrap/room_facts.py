"""Public room facts after admission. The local preview remains strictly offline."""
from __future__ import annotations

from datetime import datetime
import os
import re
from typing import Any
from zoneinfo import ZoneInfo

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.application.initiative_execution import require_initiative_context
from eva.operations.public_computation import compute_public
from eva.operations.spoken_fact_request import _INTRO, _TAIL, parse_fact


_INDOOR = re.compile(
    r"(?:(?:hoe warm|hoe koud|hoe ?veel graden) (?:is het|het is)|"
    r"(?:(?:wat|hoe hoog) is (?:nu )?)?(?:de )?(?:temperatuur|(?P<humidity>luchtvochtigheid))) "
    r"(?:(?:nu|op dit moment|hier) )?(?:in|op) (?:de |het )?"
    r"(?P<room>[^\W_]+(?:[ -][^\W_]+){0,3}?)(?: nu| op dit moment)?"
)


def _ambient(provider: Any, question: re.Match[str]) -> str | None:
    """One current measurement only. Never return names, setpoints, modes or other state."""
    from eva.operations.spoken_facts import _degrees, _fmt, _number

    room = question["room"]
    humidity = bool(question["humidity"])
    kind = "humidity" if humidity else "temperature"
    unit = "%" if humidity else "°C"
    # Resolve exact room labels and registered areas only. Ambiguity stays in Core.
    inventory = getattr(provider._device_context, "inventory", None)
    if callable(inventory):
        try:
            data = inventory()
        except (WorkInterrupted, ConversationConflict):
            raise
        except (OSError, RuntimeError):
            data = {"areas": [], "entities": provider._fetch_states()}
        if not isinstance(data, dict):
            return None
        aliases = data.get("_search_aliases", {}).get("areas", {})
        areas = [a["area_id"] for a in data["areas"]
                 if room in {n.casefold() for n in (a["name"], *aliases.get(a["area_id"], []))}]
        if len(areas) > 1:
            return None
        rows = data["entities"]
    else:
        areas, rows = [], provider._fetch_states()
    labels = {room, f"thermostaat {room}", f"{room} thermostaat"}
    values: list[float] = []
    for row in rows:
        if (not row["entity_id"].startswith("climate.") or row.get("disabled")
                or row.get("state") in (None, "", "unknown", "unavailable")):
            continue
        attrs = row.get("attributes") or {}
        name = str(row.get("name") or attrs.get("friendly_name") or "").casefold()
        slug = row["entity_id"].partition(".")[2].replace("_", " ")
        if areas and row.get("area_id"):
            if row["area_id"] not in areas:
                continue
        elif name not in labels and slug not in labels:
            continue
        raw = attrs.get("current_" + kind)
        scale = attrs.get("unit_of_measurement", unit)
        if not isinstance(raw, (float, int)) or isinstance(raw, bool):
            continue
        if not humidity and scale not in ("°C", "°F"):
            continue
        value = (raw - 32) / 1.8 if not humidity and scale == "°F" else raw
        if _number(value, 0 if humidity else -50, 100 if humidity else 60) is not None:
            values.append(value)
    if len(values) != 1:
        return None
    if humidity:
        return f"De luchtvochtigheid is daar nu {_fmt(values[0])} procent."
    return f"Daar is het nu {_degrees(values[0])}."


def room_answer(runtime: Any, turn: ConversationTurn, words: str) -> str | None:
    if answer := compute_public(words):
        return answer
    if not words or len(words) > 240 or require_initiative_context(turn) is not None:
        return None
    try:
        now = datetime.now(ZoneInfo(os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC")))
        from eva.operations.spoken_fact_request import wall_followup
        # The suffix is context, never authority. Accept only a supported
        # public weather read and validate the original request independently.
        raw, marker, topic = words.partition(" [Opnieuw lezen uit Home Assistant: ")
        if marker and words.endswith("]"):
            previous = parse_fact(topic[:-1], now.date())
            if previous and previous.kind == "weather" and wall_followup(raw, previous, now.date())[0] == words:
                words = topic[:-1]
        req = parse_fact(words, now.date())
        query = " ".join(words.casefold().replace(",", " ").rstrip("?.!").split())
        for _ in range(2):
            query = _TAIL.sub("", _INTRO.sub("", query))
        indoor = _INDOOR.fullmatch(query)
        if indoor and re.search(r"\b(?:en|niet|of|maar|morgen|gisteren)\b", indoor["room"]):
            return None
        if not indoor and (not req or req.kind != "weather"):
            return None
        # Same public forecast as public_fact_reply. Never expose a station
        # label, coordinates, raw observations or any tool to a visitor.
        from eva.operations.spoken_facts import _weather
        from eva.providers.local_fact_route import _Station
        from eva.providers.smart_home_fast_actions import SmartHomeFastActions

        providers = runtime._conversation_actions._step_tools(turn)
        stations = [p for p in providers if isinstance(p, SmartHomeFastActions)
                    and p._ha and p._ha.api_enabled]
        if len(stations) != 1:
            return None
        check_cancellation()
        result = _ambient(stations[0], indoor) if indoor else _weather(_Station(stations[0]), req, now)
        check_cancellation()
        return result
    except (WorkInterrupted, ConversationConflict):
        raise
    except (AttributeError, LookupError, ValueError, TypeError, OSError, RuntimeError, OverflowError):
        return None
