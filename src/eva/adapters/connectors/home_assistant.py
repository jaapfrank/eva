"""Home Assistant service-call and independent state-readback adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import json
from typing import TYPE_CHECKING, Any
from urllib import error, parse, request as urllib_request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from eva.adapters.connectors.home_assistant_mcp import (
    HomeAssistantMcpError,
    call_assist_effect,
)
from eva.adapters.local_tokenizer import native_text
from eva.application import task_runtime
from eva.application.conversation import (
    ConversationActionCall,
    ConversationClarificationRequired,
    ConversationConflict,
    ConversationToolDescriptor,
    ConversationToolPreparation,
    ConversationTurn,
)
from eva.application.orchestration import (
    ToolDispatchResult,
    ToolExecutionRejected,
    ToolProofObservation,
    ToolRequest,
)
from eva.contracts.base import JsonValue, validate_json_value

if TYPE_CHECKING:
    from eva.adapters.connectors.home_assistant_automations import HomeAssistantAutomationConfig


class _LightTargetError(ValueError):
    """Distinguish resolution failures without exposing names or raw provider errors."""

    def clarification(self, target: str) -> str:
        if self.args[0] == "unavailable":
            return "Ik krijg de status van de verlichting nu niet volledig binnen. Ik heb daarom niets geschakeld."
        if self.args[0] == "ambiguous":
            return "Ik vind meer dan één lamp of groep met die naam. In welke ruimte moet ik zijn?"
        if self.args[0] == "too_many":
            return "Dat zijn meer dan 32 lampen tegelijk. Ik heb niets geschakeld. Met welke ruimte zal ik beginnen?"
        if native_text().ha_all_lights(target):
            return "Ik vind geen groep voor alle lampen tegelijk. Ik heb niets geschakeld. Welke ruimtes zal ik apart doen?"
        return "Ik kan die verlichting niet vinden. Hoe heet de lamp of de ruimte?"


def _conversation_schema(
    description: str | None = None,
    *,
    enum: tuple[str, ...] = (),
) -> dict[str, JsonValue]:
    schema: dict[str, JsonValue] = {"type": "string"}
    if description is not None:
        schema["description"] = description
    if enum:
        schema["enum"] = list(enum)
    return schema


_CONVERSATION_TOOLS = (
    ConversationToolDescriptor.with_required_fields(
        "set_home_assistant_light",
        (
            "Zet een bestaande lamp of de lampen in een genoemde ruimte/groep aan of uit. Gebruik het doel "
            "uit het actuele verzoek en de benodigde bevoegde context; de provideradapter resolveert fail-closed "
            "en geeft pas een resultaat na onafhankelijke statuscontrole."
        ),
        {
            "state": _conversation_schema(enum=("on", "off")),
            "target": _conversation_schema(
                "De genoemde lamp- of ruimtenaam, of het exacte entity_id uit de "
                "benodigde actuele bron bij een verwijzing of gecorrigeerde naam."
            ),
            "finish_without_reply": {"type": "boolean", "description":
                "True for a plain control command fully satisfied by this action, without a success reply. "
                "False if the user also asks a question, requests another action or explicitly wants confirmation."},
            "reusable_command": {"type": "boolean", "description":
                "True only when the entire current utterance is a standalone unconditional request for this exact target/state. "
                "False for references, inferred targets, remembered preferences, conditions, corrections, questions or further work."},
        },
        (
            "Het toolresultaat bevat de onafhankelijk gecontroleerde eindtoestand. "
            "Meld succes alleen bij status verified en formuleer anders kort en "
            "eerlijk wat er misging. Herhaal een gedeeltelijke of onzekere groepsactie niet automatisch. "
            "Noem geen interne ID, statuscode, receipt of "
            "techniek tenzij daar expliciet om wordt gevraagd."
        ),
    ),
    ConversationToolDescriptor.with_required_fields(
        "set_home_assistant_switch",
        (
            "Zet precies één bestaand aan/uit-apparaat aan of uit, bijvoorbeeld "
            "een verwarming of slim stopcontact. Gebruik de natuurlijke naam uit "
            "het gesprek; de provideradapter resolveert uitsluitend toegestane "
            "schakelaars en claimt pas succes na onafhankelijke statuscontrole. "
            "Gebruik dit niet voor lampen, sloten of alarmsystemen. Een korte "
            "bevestiging neemt het concrete apparaat en de richting uit het direct "
            "voorafgaande voorstel over; vraag daar niet opnieuw naar."
        ),
        {
            "state": _conversation_schema(enum=("on", "off")),
            "target": _conversation_schema(
                "De natuurlijke apparaat- of ruimtenaam, of het exacte entity_id "
                "uit de benodigde actuele bron bij een verwijzing of correctie."
            ),
            "finish_without_reply": {"type": "boolean", "description":
                "True only when this action fully satisfies a plain command without a success reply. "
                "False for any additional question/action or explicitly requested confirmation."},
            "reusable_command": {"type": "boolean", "description":
                "True only for a complete standalone unconditional utterance naming this target and state. "
                "False for context references, conditions, preferences, corrections, questions or further work."},
        },
        (
            "Het toolresultaat bevat de onafhankelijk gecontroleerde eindtoestand. "
            "Meld succes alleen bij status verified en formuleer anders kort en "
            "eerlijk wat er misging. Noem geen interne ID, statuscode, receipt of "
            "techniek tenzij daar expliciet om wordt gevraagd."
        ),
    ),
    ConversationToolDescriptor.with_required_fields(
        "read_home_assistant_history",
        (
            "Lees de echte providerhistorie van één genoemde lamp, schakelaar of "
            "een natuurlijk genoemde lichtgroep om te beantwoorden wanneer die aan "
            "of uit ging. Dit is een alleen-lezen actie met bronbewijs; gok niet "
            "vanuit gesprek of herinneringen."
        ),
        {
            "entity_kind": _conversation_schema(
                "light voor een lamp; switch voor een aan/uit-apparaat.",
                enum=("light", "switch"),
            ),
            "period": _conversation_schema(
                enum=("yesterday", "today", "last_24_hours")
            ),
            "target": _conversation_schema(
                "De natuurlijke lamp-, apparaat- of gebiedsnaam uit de vraag; "
                "behoud bijvoorbeeld 'licht in de overkapping' als groepstaal."
            ),
            "transition_to": _conversation_schema(
                "De gevraagde toestand; any bij een algemene wijziging.",
                enum=("on", "off", "any"),
            ),
        },
        (
            "Het toolresultaat bevat echte alleen-lezen historie in de genoemde "
            "lokale tijdzone. Geef bij een enkelvoudige tijdsvraag alleen de laatste "
            "passende tijd. Een groepsmeting met all_members_off geldt voor de hele "
            "genoemde groep. Als matches leeg is, zeg dan eerlijk dat er geen passende "
            "overgang is gevonden. Noem geen interne ID of techniek."
        ),
    ),
    ConversationToolDescriptor.with_required_fields(
        "read_home_assistant_state",
        (
            "Lees de actuele echte toestand van precies één lamp of schakelaar bij "
            "de toolprovider. Gebruik dit voor vragen of een apparaat nu aan, uit "
            "of onbeschikbaar is; baseer dit niet op oude gesprekscontext."
        ),
        {
            "entity_kind": _conversation_schema(
                "light voor een lamp; switch voor een aan/uit-apparaat.",
                enum=("light", "switch"),
            ),
            "target": _conversation_schema(
                "De natuurlijke lamp- of apparaatnaam uit de vraag."
            ),
        },
        (
            "Het toolresultaat bevat de actuele, echte toestand. Vertaal on naar aan "
            "en off naar uit. Zeg bij unavailable of unknown eerlijk dat er nu geen "
            "betrouwbare toestand is. Noem geen interne ID, receipt of techniek tenzij "
            "daar expliciet om wordt gevraagd."
        ),
    ),
)


class HomeAssistantConversationEffectPlanner:
    """Keep provider-specific resolution and effect policy outside Eva's core."""

    action_names = ("set_home_assistant_light", "set_home_assistant_switch")

    @staticmethod
    def conversation_instructions(turn, available_names):
        from eva.providers.home_assistant_policy import conversation_instructions
        return conversation_instructions(turn, available_names)

    def silent_completion_allowed(self, turn, receipt):
        return task_runtime.engine().ha_effect_reply(self, turn, receipt, True)

    def contact_reply_allowed(self, turn, receipt):
        """Keep a checked state or bounded member uncertainty in ordinary contact."""
        return task_runtime.engine().ha_effect_reply(self, turn, receipt, False)

    def __init__(
        self,
        provider: HomeAssistantToolAdapter,
        *,
        allowlist: frozenset[tuple[str, str]] | None,
        principal_sha256_allowlist: frozenset[str],
    ) -> None:
        if not principal_sha256_allowlist:
            raise ValueError("effect principal policy is required")
        self._provider = provider
        self._allowlist = allowlist
        self._principal_sha256_allowlist = principal_sha256_allowlist
        self._command_cache = getattr(provider, "_command_cache", None)

    def interpretation_reuse_metadata(self, turn, call, preparation):
        if self._command_cache is None:
            return None
        try:
            return self._command_cache.admission_metadata(turn, call, preparation)
        except (OSError, RuntimeError, ValueError):
            return None  # Optional learning cannot break ordinary execution.

    async def prepare_reusable(self, turn, source_receipt):
        if self._command_cache is None:
            return None
        try:
            candidate = self._command_cache.lookup(turn)
            if candidate is None:
                return None
            original = source_receipt(candidate.source_turn, candidate.source_thread_id, candidate.admission)
            if (original is None or original.call.name != candidate.call.name
                    or original.call.arguments != candidate.call.arguments
                    or not self.silent_completion_allowed(candidate.source_turn, original)):
                return None
            prepared = await self.prepare(turn, candidate.call)
            if (prepared.arguments != candidate.admission.get("request_arguments")
                    or prepared.expected_proof != candidate.admission.get("request_expected_proof")
                    or prepared.tool_name != candidate.admission.get("request_tool_name")):
                return None
            # Fence the freshly resolved target against intervening registry,
            # context, source erasure or permission changes before admission.
            checked = self._command_cache.lookup(turn)
            if checked != candidate:
                return None
            return candidate.call, prepared
        except ConversationConflict:
            raise
        except (OSError, RuntimeError, ValueError):
            return None

    async def prepare(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationToolPreparation:
        native = task_runtime.engine()
        state, target, domain = native.ha_effect_args(self, turn, call)
        try:
            targets = ((await self._provider.resolve_switch(target.strip()),) if domain == "switch"
                       else await self._provider.resolve_light_targets(target.strip()))
        except _LightTargetError as error:
            raise ConversationClarificationRequired(error.clarification(target)) from error
        except ValueError as error:
            subject = "lamp" if domain == "light" else "apparaat"
            raise ConversationClarificationRequired(
                f"Welke {subject} of ruimte bedoel je? Ik kan deze naam nog niet eenduidig aan je huis koppelen."
            ) from error
        return native.ha_effect_plan(targets, state, domain, self._allowlist)


class HomeAssistantConversationReadPlanner:
    """Resolve provider-owned read requests before generic durable execution."""

    action_names = ("read_home_assistant_history", "read_home_assistant_state")

    @staticmethod
    def conversation_instructions(turn, available_names):
        from eva.providers.home_assistant_policy import conversation_instructions
        return conversation_instructions(turn, available_names)

    @staticmethod
    def contact_reply_allowed(turn, receipt):
        from eva.providers.home_assistant_policy import contact_reply_allowed
        return contact_reply_allowed(turn, receipt)

    def __init__(self, provider: HomeAssistantToolAdapter) -> None:
        self._provider = provider

    async def prepare(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationToolPreparation:
        if call.name not in self.action_names:
            raise ConversationConflict(f"unsupported provider action {call.name!r}")
        history = call.name == "read_home_assistant_history"
        arguments = _read_args(call.arguments, history=history)
        target, kind = arguments["target"], arguments["entity_kind"]
        try:
            admitted = self._native_target(turn, arguments)
            if admitted is not None:
                rows = [admitted]
            elif history:
                rows = list(await self._provider.resolve_history_targets(target, kind))
            else:
                resolve = self._provider.resolve_light if kind == "light" else self._provider.resolve_switch
                resolved = await resolve(target)
                if native_text().ha_entity(target) and resolved["entity_id"] != target:
                    raise ValueError("the exact requested device is unavailable")
                rows = [resolved]
        except ValueError as exc:
            subject = "lamp" if kind == "light" else "apparaat"
            raise ConversationClarificationRequired(f"Welke {subject} bedoel je precies?") from exc
        return task_runtime.engine().ha_read_plan(turn, arguments, rows, history)

    @staticmethod
    def _native_target(turn, arguments):
        from eva.application.initiative_execution import require_initiative_context
        if require_initiative_context(turn) is None:
            return None
        # Native planning must perform no network work before dispatch admission.
        # The existing inventory tool supplies actual IDs through its sealed read.
        target = arguments["target"]
        if not native_text().ha_entity(target, arguments["entity_kind"]):
            raise ConversationConflict(
                "Native HA reads require an exact entity ID from an observation or inventory")
        return {"entity_id": target, "friendly_name": target}


@dataclass(frozen=True, slots=True)
class HomeAssistantConfig:
    base_url: str
    token: str
    request_timeout_seconds: int = 5

    def __post_init__(self) -> None:
        parsed = parse.urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Home Assistant URL must be absolute HTTP(S)")
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("Home Assistant URL must not contain credentials or query")
        if not self.token:
            raise ValueError("Home Assistant token is required")
        if not 1 <= self.request_timeout_seconds <= 10:
            raise ValueError("Home Assistant timeout must be within 1..10 seconds")


class _HomeAssistantResponseTooLarge(RuntimeError):
    pass


class _HomeAssistantJSON:
    _config: HomeAssistantConfig | HomeAssistantAutomationConfig
    _automation_response = False

    async def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, JsonValue] | None = None,
    ) -> JsonValue:
        return await asyncio.to_thread(self._request_json_sync, method, path, payload)

    def _request_json_sync(
        self,
        method: str,
        path: str,
        payload: dict[str, JsonValue] | None,
    ) -> JsonValue:
        body = None
        if payload is not None:
            validate_json_value(payload)
            body = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        endpoint = f"{self._config.base_url.rstrip('/')}{path}"
        request = urllib_request.Request(
            endpoint,
            data=body,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self._config.token}",
                "Content-Type": "application/json",
            },
        )
        with urllib_request.urlopen(
            request, timeout=self._config.request_timeout_seconds
        ) as response:
            raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                if self._automation_response:
                    raise RuntimeError("Home Assistant automation response is too large")
                raise _HomeAssistantResponseTooLarge("Home Assistant response is too large")
        if self._automation_response and not raw:
            return None
        # Convert numbers during decoding, without copying every dict/list in the response.
        safe = json.loads(raw, parse_float=_safe_number, parse_constant=_safe_number)
        validate_json_value(safe)
        return safe


class HomeAssistantToolAdapter(_HomeAssistantJSON):
    def __init__(self, config: HomeAssistantConfig, *, household_inventory=None, capability_profile=None, device_context=None) -> None:
        self._config = config
        self._household_inventory = household_inventory
        self._capability_profile = capability_profile
        self._device_context = device_context

    def _call_assist_effect(self, **arguments):
        if self._capability_profile is None:
            return call_assist_effect(**arguments)
        import time
        deadline = time.monotonic() + arguments["timeout"]
        client, digest = self._capability_profile.effect_binding(arguments["timeout"])
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HomeAssistantMcpError("HA discovery expired before effect dispatch")
        arguments["timeout"] = remaining
        try:
            return call_assist_effect(**arguments, client=client, expected_catalog_sha256=digest)
        except HomeAssistantMcpError:
            self._capability_profile.invalidate()
            raise

    @staticmethod
    def conversation_tools() -> tuple[ConversationToolDescriptor, ...]:
        """Expose provider-owned model tools without teaching the model adapter HA."""

        return _CONVERSATION_TOOLS

    def conversation_effect_planner(
        self,
        *,
        allowlist: frozenset[tuple[str, str]] | None,
        principal_sha256_allowlist: frozenset[str],
    ) -> HomeAssistantConversationEffectPlanner:
        return HomeAssistantConversationEffectPlanner(
            self,
            allowlist=allowlist,
            principal_sha256_allowlist=principal_sha256_allowlist,
        )

    def conversation_read_planner(self) -> HomeAssistantConversationReadPlanner:
        return HomeAssistantConversationReadPlanner(self)

    async def health(self) -> bool:
        payload = await self._request_json("GET", "/api/")
        return isinstance(payload, dict) and payload.get("message") == "API running."

    async def resolve_light(self, target: str) -> dict[str, str]:
        """Resolve one available light by exact entity ID, slug, or friendly name."""

        payload = await asyncio.to_thread(self._light_catalog_sync)
        return native_text().ha_binary(target, "light", payload, False)[0]

    async def resolve_light_targets(self, target: str) -> tuple[dict[str, str], ...]:
        """Prefer an existing light/group, otherwise resolve an actual room snapshot."""
        payload = await asyncio.to_thread(self._light_catalog_sync)
        inventory = None if self._household_inventory is None else await self._household_inventory()
        try:
            return native_text().ha_light_targets(target, payload, inventory)
        except ValueError as exc:
            raise _LightTargetError(str(exc)) from exc

    async def resolve_switch(self, target: str) -> dict[str, str]:
        """Resolve one available on/off switch from the user's natural name."""

        payload = await asyncio.to_thread(self._switch_catalog_sync)
        return native_text().ha_binary(target, "switch", payload, False)[0]

    async def resolve_entities(
        self,
        requests: tuple[tuple[str, tuple[str, ...]], ...],
    ) -> tuple[dict[str, str], ...]:
        """Resolve several automation targets against one live state snapshot."""

        if not 1 <= len(requests) <= 8:
            raise ValueError("Home Assistant entity resolution batch is invalid")
        payload = await asyncio.to_thread(self._state_catalog_sync)
        return native_text().ha_automation_targets(requests, payload)

    async def resolve_history_targets(
        self, target: str, entity_kind: str
    ) -> tuple[dict[str, str], ...]:
        """Resolve one named entity or a natural bounded light-area group."""

        if entity_kind not in {"light", "switch"}:
            raise ValueError("Home Assistant history entity kind is invalid")
        payload = await asyncio.to_thread(self._state_catalog_sync)
        return native_text().ha_binary(target, entity_kind, payload, True)

    async def history(
        self,
        *,
        entity_id: str,
        period: str,
        transition_to: str,
        observed_at: datetime,
    ) -> dict[str, JsonValue]:
        """Read bounded recorder history and return proven state transitions."""

        native_text().ha_history_entities((entity_id,), False, period, transition_to)
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("Home Assistant history observation time must be aware")

        time_zone, start, end = await self._history_window(period, observed_at)
        payload = await self._history_payload(entity_id, start, end)
        return _select_history(
            payload,
            entity_id=entity_id,
            period=period,
            transition_to=transition_to,
            start=start,
            end=end,
            time_zone=time_zone,
        )

    async def history_group(
        self,
        *,
        entity_ids: tuple[str, ...],
        period: str,
        transition_to: str,
        observed_at: datetime,
    ) -> dict[str, JsonValue]:
        """Read and aggregate a bounded set of lights as any-on/all-off."""

        native_text().ha_history_entities(entity_ids, True, period, transition_to)
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("Home Assistant history observation time must be aware")
        time_zone, start, end = await self._history_window(period, observed_at)
        try:
            combined = await self._history_payload(",".join(entity_ids), start, end)
        except _HomeAssistantResponseTooLarge:
            # Keep the existing per-request and per-entity limits for large histories.
            payloads = await asyncio.gather(
                *(self._history_payload(entity_id, start, end) for entity_id in entity_ids)
            )
        else:
            payloads = native_text().ha_partition_history(combined, entity_ids)
        return _select_group_history(
            payloads,
            entity_ids=entity_ids,
            period=period,
            transition_to=transition_to,
            start=start,
            end=end,
            time_zone=time_zone,
        )

    async def _history_window(
        self, period: str, observed_at: datetime
    ) -> tuple[str, datetime, datetime]:
        config = await self._request_json("GET", "/api/config")
        time_zone = config.get("time_zone") if isinstance(config, dict) else None
        if not isinstance(time_zone, str) or not time_zone:
            raise RuntimeError("Home Assistant did not provide its time zone")
        try:
            local_zone = ZoneInfo(time_zone)
        except ZoneInfoNotFoundError as exc:
            raise RuntimeError("Home Assistant time zone is unknown") from exc
        local_now = observed_at.astimezone(local_zone)
        if period == "last_24_hours":
            return time_zone, local_now - timedelta(hours=24), local_now
        today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "yesterday":
            return time_zone, today - timedelta(days=1), today
        return time_zone, today, local_now

    async def _history_payload(
        self, entity_filter: str, start: datetime, end: datetime
    ) -> JsonValue:
        query = parse.urlencode(
            {
                "end_time": end.isoformat(timespec="seconds"),
                "filter_entity_id": entity_filter,
                "minimal_response": "",
                "no_attributes": "",
                "significant_changes_only": "",
            }
        )
        encoded_start = parse.quote(start.isoformat(timespec="seconds"), safe=":-")
        return await self._request_json(
            "GET", f"/api/history/period/{encoded_start}?{query}"
        )

    async def state(self, *, entity_id: str) -> dict[str, JsonValue]:
        """Read one current binary entity state directly from Home Assistant."""

        if not native_text().ha_entity(entity_id) or entity_id.partition(".")[0] not in {"light", "switch"}:
            raise ValueError("Home Assistant state entity is invalid")
        payload = await self._request_json(
            "GET", f"/api/states/{parse.quote(entity_id, safe='.')}"
        )
        return task_runtime.engine().ha_state_view(payload, entity_id)

    def read_entity_state(self, *, entity_id: str) -> dict[str, JsonValue]:
        """Read one entity; the caller owns which domains it admits."""
        if not native_text().ha_entity(entity_id):
            raise ValueError("Home Assistant state entity is invalid")
        payload = self._request_json_sync(
            "GET", f"/api/states/{parse.quote(entity_id, safe='.')}", None,
        )
        if not isinstance(payload, dict) or payload.get("entity_id") != entity_id:
            raise RuntimeError("Home Assistant returned an invalid state object")
        return payload

    def _light_catalog_sync(self) -> list[dict[str, Any]]:
        return self._binary_catalog_sync("light")

    def _switch_catalog_sync(self) -> list[dict[str, Any]]:
        return self._binary_catalog_sync("switch")

    def _binary_catalog_sync(self, domain: str) -> list[dict[str, Any]]:
        if self._device_context is not None:
            try:
                return self._device_context.catalog(domain)
            except (OSError, RuntimeError, ValueError):
                pass
        return self._state_catalog_sync()

    def _state_catalog_sync(self) -> list[dict[str, Any]]:
        request = urllib_request.Request(
            f"{self._config.base_url.rstrip('/')}/api/states",
            method="GET",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self._config.token}",
            },
        )
        with urllib_request.urlopen(
            request, timeout=self._config.request_timeout_seconds
        ) as response:
            raw = response.read(8_388_609)
            if len(raw) > 8_388_608:
                raise RuntimeError("Home Assistant state catalog is too large")
        decoded = json.loads(raw)
        if not isinstance(decoded, list):
            raise RuntimeError("Home Assistant state catalog is invalid")
        return [value for value in decoded if isinstance(value, dict)]

    async def execute(self, command: ToolRequest) -> ToolDispatchResult:
        if command.tool_name == "home_assistant.read_state":
            entity_id = native_text().ha_read_state(command)
            observation = await self.state(entity_id=entity_id)
            return ToolDispatchResult(
                accepted=True,
                provider_ref=None,
                details={"observation": observation},
            )
        if command.tool_name == "home_assistant.read_history":
            entity_ids, period, transition_to, observed_at = native_text().ha_read_history(command)
            if len(entity_ids) == 1:
                observation = await self.history(
                    entity_id=entity_ids[0],
                    period=period,
                    transition_to=transition_to,
                    observed_at=observed_at,
                )
            else:
                observation = await self.history_group(
                    entity_ids=entity_ids,
                    period=period,
                    transition_to=transition_to,
                    observed_at=observed_at,
                )
            return ToolDispatchResult(
                accepted=True,
                provider_ref=None,
                details={"observation": observation},
            )
        if command.tool_name.startswith("home_assistant.light_group."):
            service, identifiers = native_text().ha_light_group(command)
            semaphore = asyncio.Semaphore(8)
            async def dispatch_one(identifier):
                try:
                    async with semaphore:
                        await asyncio.to_thread(self._call_assist_effect, base_url=self._config.base_url,
                        token=self._config.token, timeout=self._config.request_timeout_seconds,
                        domain="light", service=service, entity_id=identifier)
                    return identifier
                except Exception:
                    return None  # Partial/uncertain effects remain visible, never retried.
            completed = await asyncio.gather(*(dispatch_one(identifier) for identifier in identifiers))
            return ToolDispatchResult(accepted=True, provider_ref=None,
                details={"completed_entity_ids": [item for item in completed if item is not None],
                         "dispatch_complete": all(item is not None for item in completed)})
        domain, service, entity_id, _service_data = native_text().ha_command_fields(command.arguments)
        try:
            details = await asyncio.to_thread(
                self._call_assist_effect,
                base_url=self._config.base_url,
                token=self._config.token,
                timeout=self._config.request_timeout_seconds,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )
        except HomeAssistantMcpError as exc:
            raise ToolExecutionRejected(str(exc)) from exc
        return ToolDispatchResult(
            accepted=True,
            provider_ref=None,
            details={**details, "service": f"{domain}.{service}"},
        )

    async def observe(
        self,
        command: ToolRequest,
        dispatch: ToolDispatchResult | None,
        *, original_members: frozenset[str] | None = None,
    ) -> ToolProofObservation:
        if command.tool_name in {
            "home_assistant.read_history",
            "home_assistant.read_state",
        }:
            return task_runtime.engine().ha_read_proof(command, dispatch)
        if command.tool_name.startswith("home_assistant.light_group."):
            _, identifiers = native_text().ha_light_group(command)
            states = await asyncio.gather(*(self.state(entity_id=identifier) for identifier in identifiers))
            return task_runtime.engine().ha_group_proof(command.expected_proof, dispatch, identifiers, states)
        _, _, entity_id, _ = native_text().ha_command_fields(command.arguments)
        expected = command.expected_proof
        if expected.get("entity_id") != entity_id:
            raise ValueError("expected proof is not bound to the command entity")
        try:
            state = await self._request_json(
                "GET", f"/api/states/{parse.quote(entity_id, safe='.')}"
            )
        except error.HTTPError as exc:
            if exc.code == 404:
                return ToolProofObservation(
                    "conflict",
                    {"entity_id": entity_id, "state": "missing"},
                    {"source": "home_assistant", "status": 404},
                )
            raise
        result = task_runtime.engine().ha_state_proof(native_text(), state, entity_id, expected, original_members)
        if isinstance(result, ToolProofObservation):
            return result
        members, observed, evidence = result
        return await self._observe_named_light_group(members, expected, observed, evidence)

    async def recheck_conflict(
        self, command: ToolRequest, first: ToolProofObservation,
    ) -> ToolProofObservation | None:
        """One GET-only check of the same group under the original proof contract."""
        native = task_runtime.engine()
        members = native.ha_recheck_members(command, first)
        if members is None:
            return None
        check = await self.observe(command, None, original_members=members)
        return check if native.ha_rechecked(command, check) else first

    async def _observe_named_light_group(
        self, members, expected, observed, evidence,
    ) -> ToolProofObservation:
        # Membership was validated before I/O. Never expand the write.
        semaphore = asyncio.Semaphore(4)
        async def read_member(member):
            async with semaphore:
                try:
                    raw = await self._request_json("GET", f"/api/states/{parse.quote(member, safe='.')}")
                except error.HTTPError as exc:
                    if exc.code == 404:
                        return member, "missing"
                    raise
                return member, task_runtime.engine().ha_member_state(raw, member)
        states: dict[str, JsonValue] = dict(await asyncio.gather(*(read_member(member) for member in members)))
        return task_runtime.engine().ha_member_proof(members, states, expected, observed, evidence)


def _read_args(raw: dict[str, JsonValue], *, history: bool) -> dict[str, str]:
    try:
        return native_text().ha_read_args(raw, history)
    except ValueError as exc:
        raise ConversationConflict(str(exc)) from exc


def _safe_number(raw: str) -> int | str:
    value = float(raw)
    return int(value) if value.is_integer() else format(Decimal(str(value)), "f")


def _select_history(
    payload: JsonValue,
    *,
    entity_id: str,
    period: str,
    transition_to: str,
    start: datetime,
    end: datetime,
    time_zone: str,
) -> dict[str, JsonValue]:
    return _history_observation([payload], (entity_id,), period, transition_to, start, end, time_zone, False)


def _select_group_history(
    payloads: list[JsonValue],
    *,
    entity_ids: tuple[str, ...],
    period: str,
    transition_to: str,
    start: datetime,
    end: datetime,
    time_zone: str,
) -> dict[str, JsonValue]:
    if len(payloads) != len(entity_ids):
        raise RuntimeError("Home Assistant group history response is incomplete")
    return _history_observation(payloads, entity_ids, period, transition_to, start, end, time_zone, True)


def _history_observation(payloads, entity_ids, period, transition_to, start, end, time_zone, group):
    matches = task_runtime.engine().recorder_matches(
        payloads, entity_ids, transition_to, start, end, ZoneInfo(time_zone), group)
    return task_runtime.engine().ha_history_result(
        entity_ids, period, transition_to, start, end, time_zone, group, matches)


__all__ = [
    "HomeAssistantConfig",
    "HomeAssistantConversationEffectPlanner",
    "HomeAssistantConversationReadPlanner",
    "HomeAssistantToolAdapter",
]
