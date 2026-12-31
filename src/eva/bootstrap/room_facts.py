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


def _thermostat(provider: Any, room: str, humidity: bool, inventory=None) -> float | None:
    """Legacy inventory and REST lack the live registry needed to admit sensors."""
    from eva.adapters.local_tokenizer import native_text

    if callable(inventory):
        try:
            data = inventory()
        except (WorkInterrupted, ConversationConflict):
            raise
        except (OSError, RuntimeError):
            data = None
    else:
        data = None
    if data is None:
        areas, rows = [], provider._fetch_states()
    elif not isinstance(data, dict):
        return None
    else:
        aliases = data.get("_search_aliases", {}).get("areas", {})
        areas = [{**a, "aliases": aliases.get(a["area_id"], [])} for a in data["areas"]]
        rows = data["entities"]
    states = {}
    for row in rows:
        key = row["entity_id"]
        if key.startswith("climate."):
            if key in states:
                return None
            states[key] = row
    return native_text().ha_room_measurement(
        {"areas": areas, "entities": list(states.values()), "devices": []}, states, room, humidity, False,
    )


def _ambient(provider: Any, turn: ConversationTurn, question: dict[str, str | None]) -> str | None:
    """One current measurement only. Never return names, setpoints, modes or other state."""
    from eva.operations.spoken_facts import _degrees, _fmt

    room = question["room"] or ""
    humidity = bool(question["humidity"])
    measure = getattr(provider._device_context, "room_measurement", None)
    if callable(measure):
        allow_sensor = (turn.audience.kind == "private_person"
                        and not turn.conversation_id.startswith("household:guest:")
                        and provider._principal_in_allowlist(turn) and provider.available_for(turn))
        try:
            value = measure(room, humidity, allow_sensor=allow_sensor)
        except (WorkInterrupted, ConversationConflict):
            raise
        except (OSError, RuntimeError):
            value = _thermostat(provider, room, humidity)
    else:
        value = _thermostat(provider, room, humidity, getattr(provider._device_context, "inventory", None))
    if value is None:
        return None
    if humidity:
        return f"De luchtvochtigheid is daar nu {_fmt(value)} procent."
    return f"Daar is het nu {_degrees(value)}."


def room_answer(runtime: Any, turn: ConversationTurn, words: str, recent=None) -> str | None:
    if recent is None and (answer := compute_public(words)):
        return answer
    if not words or "\n" in turn.text or require_initiative_context(turn) is not None:
        return None
    if recent is not None:
        from eva.adapters.local_tokenizer import native_text

        if answer := native_text().public_knowledge_answer(turn, recent):
            return answer
    if len(words) > 240:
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
        if indoor and recent:
            from eva.adapters.local_tokenizer import native_text
            if native_text().prompt_needs_context(recent):
                return None
        # Same public forecast as public_fact_reply. Never expose a station
        # label, coordinates, raw observations or any tool to a visitor.
        from eva.operations.spoken_facts import _weather
        from eva.providers.local_fact_route import _Station
        station = _station(runtime, turn)
        if station is None:
            return None
        check_cancellation()
        result = _ambient(station, turn, indoor) if indoor else _weather(_Station(station), req, now)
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
