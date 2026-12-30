"""Provider-owned construction of bounded Home Assistant automations."""

from __future__ import annotations

from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue


def state_action_automation(
    *,
    automation_id: str,
    alias: str,
    trigger_entity_id: str,
    trigger_to: str,
    action_entity_id: str,
    action_service: str,
) -> dict[str, JsonValue]:
    return engine().ha_automation_config(locals(), False)


def advanced_state_automation(
    *,
    automation_id: str,
    alias: str,
    trigger_entity_id: str,
    trigger_from: str | None,
    trigger_to: str,
    condition_entity_id: str | None,
    condition_state: str | None,
    actions: list[dict[str, JsonValue]],
) -> dict[str, JsonValue]:
    """Backward-compatible state-trigger wrapper around the bounded builder."""

    return engine().ha_automation_config({**locals(), "trigger_kind": "state"}, True)


def advanced_automation(
    *,
    automation_id: str,
    alias: str,
    trigger_kind: str,
    trigger_entity_id: str | None,
    trigger_from: str | None,
    trigger_to: str | None,
    trigger_at: str | None,
    trigger_above: int | None,
    trigger_below: int | None,
    condition_entity_id: str | None,
    condition_state: str | None,
    actions: list[dict[str, JsonValue]],
) -> dict[str, JsonValue]:
    """Build state, clock or numeric automations without code or templates."""

    return engine().ha_automation_config(locals(), True)


__all__ = [
    "advanced_automation",
    "advanced_state_automation",
    "state_action_automation",
]
