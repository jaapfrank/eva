"""Public room facts after admission. The local preview remains strictly offline."""
from __future__ import annotations

from datetime import UTC, datetime
import json
from math import isfinite
from time import monotonic
from typing import Any
from eva.adapters.local_tokenizer import native_text
from eva.application.cron_schedule import configured_timezone

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.application.guest_conversation import guest_turn
from eva.application.initiative_execution import require_initiative_context
from eva.operations.public_computation import classify_public
from eva.operations.spoken_fact_request import ReadPlan, read_plan


def _room_read(source, entered, read, project=None) -> tuple[bool, float | None]:
    """Record each HA attempt without any request, identity, value or error text."""
    check_cancellation()
    start = monotonic()
    status = "failed"
    try:
        data = read()
        check_cancellation()
    except (WorkInterrupted, ConversationConflict):
        status = "interrupted"
        raise
    except TimeoutError:
        status = "timeout"
    except (OSError, RuntimeError):
        pass
    else:
        value = project(data) if project is not None and data is not None else data
        if (type(value) is not int and type(value) is not float) or not isfinite(value):
            value = None
        status = "measured" if value is not None else "unavailable"
        # A fenced live read that yielded no unique value is conclusive.
        # Only a missing transport or inventory permits a fresh REST read.
        return project is None or data is not None, value
    finally:
        try:
            print(json.dumps({"event": "eva_room_read", "source": source, "status": status,
                              "checked_at": datetime.now(UTC).isoformat(),
                              "before_read_ms": round((start - entered) * 1000) if entered is not None else None,
                              "duration_ms": round((monotonic() - start) * 1000)}), flush=True)
        except (OSError, ValueError):
            pass
    return False, None


def _thermostat(provider: Any, room: str, humidity: bool, inventory=None, *, entered=None) -> float | None:
    """Legacy inventory and REST lack the live registry needed to admit sensors."""
    def project(data):
        return native_text().ha_thermostat(data, room, humidity) if isinstance(data, dict) else None

    if callable(inventory):
        received, value = _room_read("ha_inventory", entered, inventory, project)
        if received:
            return value
    _, value = _room_read("ha_rest_states", entered, provider._fetch_states,
                          lambda rows: project({"areas": [], "entities": rows}))
    return value


class RoomMeasurement(str):
    """Keep live home readings out of the public speech cache."""


class RoomUnavailable(RoomMeasurement):
    """No unique measurement is available for the requested scope."""


def spoken_room_answer(runtime: Any, words: str, audience: str) -> RoomMeasurement | None:
    """Read one complete local utterance without admitting a conversation or running a model."""
    if native_text().local_voice_read(words) != "room":
        return None
    if audience == "guest":
        turn = runtime.build_shared_room_turn(words, audience_mode="guest")
        if not isinstance(turn, ConversationTurn) or not guest_turn(turn):
            return None
        runtime.admit_turn_audience(turn)
        # A new visitor conversation never borrows a resident's instructions or room.
        answer = room_answer(runtime, turn, words, (), admitted=True)
    elif audience == "owner":
        from eva.bootstrap.dashboard_work_context import _validate_current, owner_turn
        from eva.bootstrap.family_life import with_family_context
        from eva.bootstrap.private_continuity import with_private_continuity

        service, turn = owner_turn(runtime, words)
        runtime.admit_turn_audience(turn)
        # No incoming messages to merge. Keep the same bounded dashboard history
        # and cross-channel instruction checks as the ordinary admitted turn.
        recent = runtime._journal(turn).recent(turn, exclude_message_id=turn.message_id)
        recent = with_private_continuity(runtime, turn, recent)
        recent = with_family_context(runtime, turn, recent)
        answer = room_answer(runtime, turn, words, recent, admitted=True)
        _validate_current(runtime, service, turn)
    else:
        return None
    return answer if isinstance(answer, RoomMeasurement) else None


def _ambient(provider: Any, turn: ConversationTurn, question: dict[str, str | None], *,
             entered: float, followup: bool, admitted: bool, whole_home: bool) -> str | None:
    """One current measurement only. Never return names, setpoints, modes or other state."""
    from eva.operations.spoken_facts import _degrees, _fmt

    room = question["room"] or ""
    humidity = bool(question["humidity"])
    from eva.adapters.connectors.home_assistant_context import HomeAssistantDeviceContext

    context = provider._device_context
    measure = getattr(context, "room_measurement", None)
    if turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id:
        return None
    resident = not guest_turn(turn)
    allow_sensor = resident and provider._principal_in_allowlist(turn) and provider.available_for(turn)
    if (followup or (admitted and resident)) and not allow_sensor:
        return None
    if callable(measure):
        known = False
        bounds: tuple[int, float, float] | None = None

        def reading():
            nonlocal known, bounds
            if admitted and allow_sensor and isinstance(context, HomeAssistantDeviceContext):
                if whole_home and not humidity:
                    exact, bounds = context.home_temperature(room)
                    return bounds[1] if bounds else exact
                known, result = context.room_reading(room, humidity, allow_sensor=True)
                return result
            return measure(room, humidity, allow_sensor=allow_sensor)

        received, value = _room_read("ha_subscribe_entities", entered, reading)
        if received and bounds and value is not None:
            return _thermostat_summary(bounds)
        if received and known and value is None and not whole_home:
            quantity = "luchtvochtigheid" if humidity else "temperatuur"
            return RoomUnavailable(f"Ik kan de {quantity} in die kamer nu niet betrouwbaar vaststellen.")
        if not received:
            value = _thermostat(provider, room, humidity, entered=entered)
    else:
        inventory = getattr(context, "inventory", None)
        value = _thermostat(provider, room, humidity, inventory, entered=entered)
    if value is None:
        return None
    if whole_home:
        if humidity:
            return RoomMeasurement(f"De luchtvochtigheid in huis is nu {_fmt(value)} procent.")
        return RoomMeasurement(f"In huis is het nu {_degrees(value)}.")
    if humidity:
        return RoomMeasurement(f"De luchtvochtigheid is daar nu {_fmt(value)} procent.")
    return RoomMeasurement(f"Daar is het nu {_degrees(value)}.")


def _thermostat_summary(bounds: tuple[int, float, float]) -> RoomMeasurement:
    from eva.operations.spoken_facts import _degrees, _fmt

    count, low, high = bounds
    if count == 1:
        return RoomMeasurement(f"De thermostaat meet nu {_degrees(low)}.")
    if _fmt(low) == _fmt(high):
        return RoomMeasurement(f"De thermostaten meten allemaal {_degrees(low)}.")
    return RoomMeasurement(f"De thermostaten meten tussen {_fmt(low)} en {_degrees(high)}.")


def room_answer(runtime: Any, turn: ConversationTurn, words: str, recent=None,
                plan: ReadPlan | None = None, admitted: bool = False) -> str | None:
    entered = monotonic()
    if recent is None:
        answer, plan = classify_public(words)
        if answer:
            return answer
    if not words or "\n" in turn.text or require_initiative_context(turn) is not None:
        return None
    if recent is not None:
        if answer := native_text().public_knowledge_answer(turn, recent):
            return answer
    if len(words) > 240:
        return None
    clarification = None
    try:
        now = datetime.now(configured_timezone(fallback="UTC"))
        if plan is None or plan.text != words or plan.now.date() != now.date():
            plan = read_plan(words, now)
        req, indoor = plan.fact, plan.indoor
        whole_home = bool(indoor and plan.action == "lees_klimaat")
        if indoor and recent and native_text().prompt_needs_context(recent, indoor=bool(indoor["room"])):
            return None
        if whole_home and indoor:
            # A missing location is not a request for the previous room.
            # An explicit house label must match the source, never a
            # thermostat selected merely because it was first or unique.
            if not indoor["room"]:
                return RoomUnavailable("In welke ruimte wil je de luchtvochtigheid weten?" if indoor["humidity"] else
                                       "Bedoel je de buitentemperatuur of die in een bepaalde kamer?")
            clarification = RoomUnavailable("Ik heb geen eenduidige meting voor het hele huis. Welke kamer bedoel je?")
        reference = not indoor and recent and native_text().room_reference(turn, recent, words)
        if reference:
            room, humidity = reference
            indoor = {"room": room, "humidity": "luchtvochtigheid" if humidity else None}
        if not indoor and (not req or req.kind != "weather"):
            return None
        # Same public forecast as public_fact_reply. Never expose a station
        # label, coordinates, raw observations or any tool to a visitor.
        from eva.operations.spoken_facts import _weather
        from eva.providers.local_fact_route import _Station
        station = _station(runtime, turn)
        if station is None:
            return clarification
        check_cancellation()
        result = (_ambient(station, turn, indoor, entered=entered, followup=bool(reference),
                           admitted=admitted, whole_home=whole_home) if indoor
                  else _weather(_Station(station), req, now))
        check_cancellation()
        return result or clarification
    except (WorkInterrupted, ConversationConflict):
        raise
    except (AttributeError, LookupError, ValueError, TypeError, OSError, RuntimeError, OverflowError):
        return clarification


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
