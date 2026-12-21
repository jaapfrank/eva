"""Public room facts after admission. The local preview remains strictly offline."""
from __future__ import annotations

from datetime import datetime
import os
from typing import Any
from zoneinfo import ZoneInfo

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.application.initiative_execution import require_initiative_context
from eva.operations.public_computation import compute_public
from eva.operations.spoken_fact_request import parse_fact


def room_answer(runtime: Any, turn: ConversationTurn, words: str) -> str | None:
    if answer := compute_public(words):
        return answer
    if not words or len(words) > 240 or require_initiative_context(turn) is not None:
        return None
    try:
        now = datetime.now(ZoneInfo(os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC")))
        req = parse_fact(words, now.date())
        if not req or req.kind != "weather":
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
        result = _weather(_Station(stations[0]), req, now)
        check_cancellation()
        return result
    except (WorkInterrupted, ConversationConflict):
        raise
    except (AttributeError, LookupError, ValueError, TypeError, OSError, RuntimeError, OverflowError):
        return None
