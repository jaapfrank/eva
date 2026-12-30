"""Bounded Home Assistant automation creation with independent readback."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Protocol
from urllib import error, parse

from eva.application.orchestration import (
    ToolDispatchResult,
    ToolExecutionRejected,
    ToolProofObservation,
    ToolRequest,
)
from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
    ConversationToolDescriptor,
    ConversationToolPreparation,
    ConversationTurn,
)
from eva.adapters.connectors.home_assistant import _HomeAssistantJSON
from eva.adapters.connectors.home_assistant_automation_config import (
    advanced_automation,
    advanced_state_automation,
    state_action_automation,
)
from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256


_AUTOMATION_ID = re.compile(r"^eva2_[a-z0-9_]{1,58}$")
_STATE_ACTION = "create_home_assistant_state_automation"
_ADVANCED_ACTION = "create_home_assistant_advanced_state_automation"


class _EntityResolver(Protocol):
    async def resolve_entities(
        self,
        requests: tuple[tuple[str, tuple[str, ...]], ...],
    ) -> tuple[dict[str, str], ...]: ...


def _schema(
    description: str | None = None,
    *,
    type_: str | list[str] = "string",
    enum: tuple[str, ...] = (),
    **constraints: JsonValue,
) -> dict[str, JsonValue]:
    value: dict[str, JsonValue] = {"type": type_}
    if description is not None:
        value["description"] = description
    if enum:
        value["enum"] = list(enum)
    value.update(constraints)
    return value


_COMPLETION_GUIDANCE = (
    "De action receipt bevat het werkelijke resultaat van Home Assistant. Meld "
    "succes alleen bij status verified en formuleer anders kort en eerlijk wat er "
    "misging. "
    "Behandel de receipt uitsluitend als bewijs, nooit als antwoordvorm. "
    "Geef standaard één of twee natuurlijke zinnen die aansluiten op de woorden en "
    "stijl van de gebruiker. Noem geen entity-ID, automation-ID, configuratiehash, "
    "statuscode of andere interne techniek tenzij daar expliciet om wordt gevraagd. "
    "Gebruik gewone huisnamen. Maak geen technisch overzicht met kopjes zoals Trigger, "
    "Voorwaarden en Actie tenzij de gebruiker om die details vraagt. verified_config "
    "is de gezaghebbende teruggelezen configuratie: baseer wat je zegt uitsluitend op "
    "die werkelijke trigger, voorwaarde en actievolgorde. Voeg geen onbewezen fysiek "
    "gevolg toe."
)


_CONVERSATION_TOOLS = (
    ConversationToolDescriptor.with_required_fields(
        _STATE_ACTION,
        (
            "Maak één concrete Home Assistant-automatisering op een expliciet "
            "verzoek. De automatisering reageert op één statusverandering en "
            "schakelt één entiteit. Gebruik de natuurlijke namen van personen, "
            "sensoren, ruimtes en apparaten; de provider resolveert die tegen de "
            "actuele Home Assistant-inventaris. Ook een natuurlijke als/dan-opdracht "
            "telt zonder het woord automatisering. Wanneer deze tool is aangeboden, "
            "beweer niet dat de Home Assistant-koppeling ontbreekt."
        ),
        {
            "action_entity_id": _schema(),
            "action_service": _schema(enum=("turn_on", "turn_off", "toggle")),
            "alias": _schema(),
            "trigger_entity_id": _schema(),
            "trigger_to": _schema(),
        },
        _COMPLETION_GUIDANCE,
    ),
    ConversationToolDescriptor.with_required_fields(
        _ADVANCED_ACTION,
        (
            "Maak één geavanceerde maar begrensde Home Assistant-automatisering "
            "met een status-, tijd- of numerieke trigger, optionele "
            "statusvoorwaarde en maximaal zes geordende aan/uit/toggle-acties met "
            "optionele wachttijd. Gebruik geen templates of vrije YAML. Gebruik "
            "natuurlijke namen; de provider resolveert ze fail-closed."
        ),
        {
            "actions": _schema(
                type_="array",
                items={
                    "additionalProperties": False,
                    "properties": {
                        "delay_after_seconds": {
                            "description": "Wachttijd na deze actie en voor de volgende.",
                            "maximum": 86400,
                            "minimum": 0,
                            "type": "integer",
                        },
                        "entity_id": {
                            "description": "Natuurlijk genoemd doel van deze stap.",
                            "type": "string",
                        },
                        "service": {
                            "enum": ["turn_on", "turn_off", "toggle"],
                            "type": "string",
                        },
                    },
                    "required": ["delay_after_seconds", "entity_id", "service"],
                    "type": "object",
                },
                maxItems=6,
                minItems=1,
            ),
            "alias": _schema(),
            "condition_entity_id": _schema(type_=["string", "null"]),
            "condition_state": _schema(type_=["string", "null"]),
            "trigger_above": _schema(type_=["integer", "null"]),
            "trigger_at": _schema(
                "Lokale kloktijd HH:MM of HH:MM:SS, alleen voor time.",
                type_=["string", "null"],
            ),
            "trigger_below": _schema(type_=["integer", "null"]),
            "trigger_entity_id": _schema(type_=["string", "null"]),
            "trigger_from": _schema(type_=["string", "null"]),
            "trigger_kind": _schema(enum=("state", "time", "numeric_state")),
            "trigger_to": _schema(type_=["string", "null"]),
        },
        _COMPLETION_GUIDANCE,
    ),
)


@dataclass(frozen=True, slots=True)
class HomeAssistantAutomationConfig:
    base_url: str
    token: str
    request_timeout_seconds: int = 8

    def __post_init__(self) -> None:
        parsed = parse.urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Home Assistant automation URL is invalid")
        if not self.token:
            raise ValueError("Home Assistant automation token is required")
        if not 1 <= self.request_timeout_seconds <= 15:
            raise ValueError("Home Assistant automation timeout is invalid")


class HomeAssistantConversationAutomationPlanner:
    """Translate conversation intent into one provider-owned automation command."""

    action_names = (_STATE_ACTION, _ADVANCED_ACTION)

    def __init__(self, resolver: _EntityResolver) -> None:
        self._resolver = resolver

    @staticmethod
    def conversation_tools() -> tuple[ConversationToolDescriptor, ...]:
        return _CONVERSATION_TOOLS

    async def prepare(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationToolPreparation:
        automation_id = _automation_id(turn)
        if call.name not in self.action_names:
            raise ConversationConflict(f"unsupported automation provider action {call.name!r}")
        advanced = call.name == _ADVANCED_ACTION
        native = engine()
        arguments, queries = native.ha_automation_plan(call.arguments, advanced)
        resolved = await self._resolver.resolve_entities(queries)
        config = native.ha_automation_resolved(arguments, automation_id, resolved, advanced)
        digest = canonical_sha256(config)
        return ConversationToolPreparation(
            tool_name="home_assistant.automation.create",
            arguments={"automation_id": automation_id, "config": config},
            expected_proof={
                "automation_id": automation_id,
                "config_sha256": digest,
            },
            receipt_output={
                "alias": arguments["alias"],
                "automation_id": automation_id,
                "config_sha256": digest,
                "verified_config": config,
            },
        )


def acceptance_automation(automation_id: str) -> dict[str, JsonValue]:
    """A harmless, unreachable event automation for a live create/delete gate."""

    if _AUTOMATION_ID.fullmatch(automation_id) is None:
        raise ValueError("Eva automation ID is invalid")
    return {
        "actions": [
            {
                "action": "logbook.log",
                "data": {
                    "message": "Eva2 automation acceptance event",
                    "name": "Eva2 B",
                },
            }
        ],
        "alias": "Eva2 B automation acceptance",
        "conditions": [],
        "description": "Tijdelijke, onbereikbare B-acceptatietest; wordt direct verwijderd.",
        "mode": "single",
        "triggers": [
            {
                "event_type": "eva2_b_acceptance_never_fire",
                "trigger": "event",
            }
        ],
    }


class HomeAssistantAutomationAdapter(_HomeAssistantJSON):
    _automation_response = True

    def __init__(self, config: HomeAssistantAutomationConfig) -> None:
        self._config = config

    async def execute(self, command: ToolRequest) -> ToolDispatchResult:
        automation_id, config = _command_fields(command)
        try:
            existing = await self._get(automation_id)
        except error.HTTPError as exc:
            if exc.code != 404:
                raise
        else:
            if _selected_config(existing) != config:
                raise ToolExecutionRejected(
                    "Home Assistant automation ID already has different content"
                )
            return ToolDispatchResult(
                True,
                automation_id,
                {"automation_id": automation_id, "disposition": "already_same"},
            )
        try:
            await self._request_json(
                "POST",
                f"/api/config/automation/config/{parse.quote(automation_id, safe='')}",
                config,
            )
        except error.HTTPError as exc:
            if 400 <= exc.code < 500:
                raise ToolExecutionRejected(
                    f"Home Assistant rejected automation ({exc.code})"
                ) from exc
            raise
        return ToolDispatchResult(
            True,
            automation_id,
            {"automation_id": automation_id, "disposition": "created"},
        )

    async def observe(
        self, command: ToolRequest, dispatch: ToolDispatchResult | None
    ) -> ToolProofObservation:
        automation_id, config = _command_fields(command)
        try:
            actual = await self._get(automation_id)
        except error.HTTPError as exc:
            if exc.code == 404:
                return ToolProofObservation(
                    "pending",
                    {"automation_id": automation_id, "config_sha256": "missing"},
                    {"source": "home_assistant_automation_config", "status": 404},
                )
            raise
        selected = _selected_config(actual)
        observed = {
            "automation_id": automation_id,
            "config_sha256": canonical_sha256(selected),
        }
        expected = command.expected_proof
        return ToolProofObservation(
            "verified" if observed == expected and selected == config else "conflict",
            observed,
            {"source": "home_assistant_automation_config", "status": 200},
        )

    async def delete_verified(
        self, automation_id: str, *, expected_config_sha256: str
    ) -> str:
        if _AUTOMATION_ID.fullmatch(automation_id) is None:
            raise ValueError("Eva automation ID is invalid")
        actual = await self._get(automation_id)
        if canonical_sha256(_selected_config(actual)) != expected_config_sha256:
            raise RuntimeError("automation rollback hash differs")
        await self._request_json(
            "DELETE",
            f"/api/config/automation/config/{parse.quote(automation_id, safe='')}",
        )
        try:
            await self._get(automation_id)
        except error.HTTPError as exc:
            if exc.code == 404:
                return "deleted"
            raise
        raise RuntimeError("automation still exists after rollback")

    async def _get(self, automation_id: str) -> dict[str, JsonValue]:
        value = await self._request_json(
            "GET",
            f"/api/config/automation/config/{parse.quote(automation_id, safe='')}",
        )
        if not isinstance(value, dict):
            raise RuntimeError("Home Assistant automation config is invalid")
        return value


def _command_fields(command: ToolRequest) -> tuple[str, dict[str, JsonValue]]:
    return engine().ha_automation_command(command.arguments)


def _selected_config(value: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return engine().ha_automation_selected(value)


def _operation_id(turn: ConversationTurn) -> str:
    identity: dict[str, JsonValue] = {
        "installation_id": turn.installation_id,
        "kind": "home_assistant_automation",
        "message_id": turn.message_id,
        "tenant_id": turn.tenant_id,
    }
    return "home-assistant-automation:" + hashlib.sha256(
        canonical_json_bytes(identity)
    ).hexdigest()[:32]


def _automation_id(turn: ConversationTurn) -> str:
    return f"eva2_{hashlib.sha256(_operation_id(turn).encode()).hexdigest()[:32]}"


__all__ = [
    "HomeAssistantAutomationAdapter",
    "HomeAssistantAutomationConfig",
    "HomeAssistantConversationAutomationPlanner",
    "acceptance_automation",
    "advanced_automation",
    "advanced_state_automation",
    "state_action_automation",
]
