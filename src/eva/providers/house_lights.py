"""One explicit lighting request, bound to ordinary lights and fresh state.

This resolver selects no switches, grouped devices, configuration lights or
hidden helpers. The caller still owns the original audience and effect grant.
"""
from __future__ import annotations

from eva.application.task_runtime import engine

import time as time
from typing import Any, NamedTuple
from urllib.error import HTTPError as HTTPError

from eva.application.cancellation import WorkInterrupted as WorkInterrupted, check_cancellation as check_cancellation
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt as ConversationActionReceipt,
    ConversationConflict as ConversationConflict,
)
from eva.application.direct_contact import current_utterance as current_utterance


ALL_LIGHTS = "alle lampen"


class LightRequest(NamedTuple):
    state: str
    bedtime: bool
    room: str


def light_request(text: str) -> LightRequest | None:
    """Parse only the complete current utterance, excluding voice history."""
    parsed = engine().ha_light_request(globals(), text)
    return LightRequest(*parsed) if parsed is not None else None


def light_call(turn, name: str) -> ConversationActionCall | None:
    return engine().ha_light_call(globals(), turn, name)


def registered_rooms(url: str, token: str) -> dict[str, Any]:
    from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter

    admin = HomeAssistantAdminAdapter(base_url=url, token=token)
    deadline = time.monotonic() + 2.5
    with admin._session(deadline=deadline) as socket:
        areas, devices, entities = (
            admin._command(socket, index, "config/" + name + "_registry/list", deadline=deadline)
            for index, name in enumerate(("area", "device", "entity"), 1)
        )
    return engine().ha_light_registry(areas, devices, entities)


def ordinary_lights(endpoint, token, room=""):
    return engine().ha_light_targets(registered_rooms(endpoint, token), room)


def is_individual_light(key, attrs) -> bool:
    return engine().ha_light_individual(key, attrs)


def _individual(rows, allowed):
    return engine().ha_light_states(rows, allowed)


def change_lights(call, registered, states, send, refresh, single):
    """The host owns authorized writes and fresh readback callbacks."""
    return engine().ha_light_change(globals(), call, registered, states, send, refresh, single)


def light_reply(turn, receipt) -> str:
    return engine().ha_light_reply(globals(), turn, receipt)
