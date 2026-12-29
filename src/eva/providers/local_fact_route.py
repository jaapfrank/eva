"""Model-selected local fact, with the time and source fixed by the host."""
from __future__ import annotations

from datetime import date, datetime
import os
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict, ConversationTurn,
)
from eva.application.direct_contact import current_utterance
from eva.adapters.local_tokenizer import native_text
from eva.operations.spoken_fact_request import FactRequest, from_offset
from eva.operations.spoken_facts import _calendar, _weather

if TYPE_CHECKING:
    from eva.providers.smart_home_fast_actions import SmartHomeFastActions


TARGETS = ("clock", "date", "weekday", "week", "weather", "temperature", "rain", "wind", "chance", "amount")
_OPERATION = "read_local_fact"


def question_key(text: str) -> str | None:
    if not text or len(text) > 200:
        return None
    return native_text().voice_fact_key(" ".join(text.casefold().split()))


def _request(words: str, target: str, today: date) -> FactRequest | None:
    return from_offset(native_text().voice_fact_target(words, target, today.weekday()), today)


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
