"""Public room facts after admission. The local preview remains strictly offline."""
from __future__ import annotations

from datetime import UTC, datetime
import json
from typing import Any
from eva.application.cron_schedule import configured_timezone

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.application.initiative_execution import require_initiative_context
from eva.operations.public_computation import compute_public
from eva.operations.spoken_fact_request import indoor_measurement, parse_fact


def _ambient(provider: Any, question: dict[str, str | None]) -> str | None:
    """One current measurement only. Never return names, setpoints, modes or other state."""
    from eva.operations.spoken_facts import _degrees, _fmt, _number

    room = question["room"] or ""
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
        now = datetime.now(configured_timezone(fallback="UTC"))
        from eva.operations.spoken_fact_request import wall_followup
        # The suffix is context, never authority. Accept only a supported
        # public weather read and validate the original request independently.
        raw, marker, topic = words.partition(" [Opnieuw lezen uit Home Assistant: ")
        if marker and words.endswith("]"):
            previous = parse_fact(topic[:-1], now.date())
            if previous and previous.kind == "weather" and wall_followup(raw, previous, now.date())[0] == words:
                words = topic[:-1]
        req = parse_fact(words, now.date())
        indoor = indoor_measurement(words)
        if not indoor and (not req or req.kind != "weather"):
            return None
        # Same public forecast as public_fact_reply. Never expose a station
        # label, coordinates, raw observations or any tool to a visitor.
        from eva.operations.spoken_facts import _weather
        from eva.providers.local_fact_route import _Station
        station = _station(runtime, turn)
        if station is None:
            return None
        check_cancellation()
        result = _ambient(station, indoor) if indoor else _weather(_Station(station), req, now)
        check_cancellation()
        return result
    except (WorkInterrupted, ConversationConflict):
        raise
    except (AttributeError, LookupError, ValueError, TypeError, OSError, RuntimeError, OverflowError):
        return None


def _station(runtime: Any, turn: ConversationTurn) -> Any:
    from eva.providers.smart_home_fast_actions import SmartHomeFastActions

    providers = runtime._conversation_actions._step_tools(turn)
    stations = [p for p in providers if isinstance(p, SmartHomeFastActions)
                and p._ha and p._ha.api_enabled]
    return stations[0] if len(stations) == 1 else None


def resident_town(runtime: Any, turn: ConversationTurn) -> str:
    """Use exactly the authorized, current home zone exposed to this turn."""
    try:
        station = _station(runtime, turn)
        return station.resident_home_town(turn) if station is not None else ""
    except (WorkInterrupted, ConversationConflict):
        raise
    except (AttributeError, LookupError, ValueError, TypeError, OSError, RuntimeError):
        return ""


def resident_snapshot(runtime: Any, turn: ConversationTurn) -> tuple[dict, str, str] | None:
    """Verify the current binding without loading exchanges or repairing the store."""
    from eva.application.household_head_settings import HouseholdHeadSettings
    channel = turn.conversation_id
    if not (channel.startswith(("dashboard:", "telegram:")) or channel == f"voice:room:{turn.principal_id}"):
        return None
    try:
        reader = runtime.private_person_memory_sources(turn.principal_id)
        if not reader._private_channels(turn):
            return None
        reader.owner_identity(now=datetime.now(UTC))
        store = HouseholdHeadSettings()
        # The writer replaces the complete file atomically. Never use a default profile.
        state = json.loads(store.state_file.read_bytes())
        if (not isinstance(state, dict) or state.get("contract") != "EvaHouseholdHeadState/v1"
                or not isinstance(state.get("eva_profile"), dict)
                or not isinstance(state.get("members"), list)
                or not isinstance(state["eva_profile"].get("display_name"), str)
                or not all(isinstance(m, dict) and isinstance(m.get("display_name"), str)
                           and isinstance(m.get("home_location", ""), str) for m in state["members"])):
            return None
        return state, str(reader._owner), str(reader._binding)
    except (WorkInterrupted, ConversationConflict):
        raise
    except (AttributeError, LookupError, ValueError, TypeError, OSError, RuntimeError):
        return None
