"""Fast 1-step owner/household Home Assistant climate, sensor, light, scene & automation adapter.

Executes bounded, readback-verified LAN Home Assistant reads and everyday controls
in a single foreground step (<50ms LAN round-trip) without hardcoded Dutch templates
or multi-round inventory discovery.
"""

from __future__ import annotations

from datetime import datetime
import json
import re
import os
from typing import TYPE_CHECKING, Any
from urllib import error, parse
from zoneinfo import ZoneInfo

from eva.application.guest_conversation import guest_turn as guest_turn
from eva.application.cancellation import WorkInterrupted
from eva.providers.home_effects import verify_changes as verify_changes
from eva.providers import house_lights, learned_controls, private_light_recovery
from eva.adapters.connectors.home_assistant_family_calendar import (
    CalendarScopeRequired as CalendarScopeRequired, calendar_sort_key as calendar_sort_key,
    configured_family_calendar_entity,
    read_calendar_batch, read_family_calendar,
)
from eva.adapters.local_tokenizer import native_text as native_text
from eva.application.task_runtime import engine
from eva.adapters.connectors.home_assistant_rooms import (
    AmbiguousHomeTarget, ROOM_SYNONYMS,
    ha_http_request,
    normalize_room_tokens,
)
from eva.application.conversation import (
    ConversationActionCall, ConversationActionInputRejected,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationToolDescriptor,
)
from eva.application.initiative_execution import require_initiative_context as require_initiative_context
from eva.domain.lean_policy_gate import is_forbidden_ha_domain

if TYPE_CHECKING:
    from eva.providers.home_assistant import HomeAssistantProviderSettings


_normalize_room_tokens = normalize_room_tokens
_READABLE_DOMAINS = frozenset({"climate", "weather", "sensor", "binary_sensor", "light", "switch", "scene", "media_player", "automation", "fan"})

SMART_HOME_LIVE = ConversationToolDescriptor(
    name="control_or_read_smart_home",
    description="Read and control authorized Home Assistant state.",
    input_schema={
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["read_local_fact", "read_climate", "set_climate", "read_status", "read_presence", "read_family_calendar", "read_calendars", "control_lights", "activate_scene", "control_media", "list_or_toggle_automation"],
            },
            "target": {"type": ["string", "null"], "maxLength": 120},
            "calendar_date": {"type": ["string", "null"], "maxLength": 21,
                              "description": "YYYY-MM-DD or inclusive date/date for read_calendars."},
            "calendar_query": {"type": ["string", "null"], "maxLength": 80,
                               "description": "Title substring; one calendar."},
            "calendar_limit": {"type": ["integer", "null"], "minimum": 1, "maximum": 15},
            "domain": {"type": ["string", "null"], "maxLength": 32},
            "state": {"type": ["string", "null"], "enum": ["on", "off", "toggle", None]},
            "temperature_c": {"type": ["string", "integer", "null"], "maxLength": 16},
            "hvac_mode": {"type": ["string", "null"], "enum": ["heat", "off", "auto", "cool", None]},
            "brightness_pct": {"type": ["integer", "null"], "minimum": 1, "maximum": 100},
            "color_temp_kelvin": {"type": ["integer", "null"], "minimum": 2000, "maximum": 6500},
            "rgb_color": {"type": ["array", "null"], "items": {"type": "integer", "minimum": 0, "maximum": 255}, "minItems": 3, "maxItems": 3},
            "media_action": {"type": ["string", "null"], "enum": ["play", "pause", "stop", "turn_on", "turn_off", "volume_set", None]},
            "volume_pct": {"type": ["integer", "null"], "minimum": 0, "maximum": 100},
            "automation_action": {"type": ["string", "null"], "enum": ["list", "turn_on", "turn_off", "toggle", "trigger", None]},
        },
        "required": ["operation"],
        "additionalProperties": False,
    },
    completion_guidance=(
        "Antwoord kort met gemeten waarden en eenheden. Controleer altijd status, completeness "
        "(complete, partial, unavailable) en sources_unavailable: presenteer een gedeeltelijk resultaat "
        "of een lege lijst bij ontbrekende bronnen nooit als volledig gecontroleerd. Noem onbereikbare "
        "of niet gecontroleerde bronnen (sources_not_checked_count). Bij target_not_found: meld dat de "
        "genoemde bron niet gevonden is, of vraag welke bedoeld wordt bij ambiguous_target; verbreed "
        "de vraag niet naar andere bronnen. Aanwezigheid is een Home Assistant-indicatie, "
        "geen zekerheid of locatie. Lees geen ruwe entity ID's voor."
    ),
)

def _sanitize_source_label(raw_name: str, entity_id: str) -> str:
    return engine().ha_source_label(raw_name, entity_id)


def _safe_summary(row: dict[str, Any]) -> dict[str, Any]:
    return engine().ha_summary(row)


class SmartHomeFastActions:
    """Single-step foreground smart-home read & control backed by existing HA authority."""

    supports_indexed_steps = True
    action_names = (SMART_HOME_LIVE.name,)

    @staticmethod
    def conversation_tools() -> tuple[ConversationToolDescriptor, ...]:
        return (SMART_HOME_LIVE,)

    def __init__(self, ha_settings: HomeAssistantProviderSettings | None, *, device_context=None, effect_engine=None) -> None:
        self._ha, self._device_context = ha_settings, device_context
        self._effect_engine = effect_engine

    def _principal_in_allowlist(self, turn: Any) -> bool:
        return engine().ha_authority(self, turn, "allowlist")

    def _private_calendar_owner(self, turn: Any) -> bool:
        return engine().ha_authority(self, turn, "calendar")

    def _is_authorized(self, turn: Any, *, write_effect: bool = False) -> bool:
        return engine().ha_authority(self, turn, "write" if write_effect else "read")

    def available_for(self, turn: Any) -> bool:
        return self._is_authorized(turn, write_effect=False)

    def _may_reuse(self, turn, call):
        if self._ha is None or not self._ha.api_enabled or not self._principal_in_allowlist(turn):
            return False
        return self._is_authorized(turn, write_effect=not learned_controls.is_read(call))

    def explicit_action(self, turn):
        if (self._ha is None or not self._ha.api_enabled or not self._principal_in_allowlist(turn)
                or not self.available_for(turn)):
            return None
        call = (house_lights.light_call(turn, SMART_HOME_LIVE.name)
                or learned_controls.lookup(turn, self._ha.endpoint_url, SMART_HOME_LIVE.name,
                                           live_catalog=callable(getattr(self._device_context, "catalog", None))))
        if call is None and (source := self._first_source(turn)):
            call = source[0]
        return call if call is not None and self._may_reuse(turn, call) else None

    def _first_source(self, turn):
        try:
            return learned_controls.first_source(turn, SMART_HOME_LIVE.name,
                                                  getattr(self._device_context, "catalog", None))
        except (ConversationConflict, WorkInterrupted):
            raise
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            return None

    def discovered_read_result(self, turn, receipts):
        if (len(receipts) == 2 and receipts[0].call.name == "discover_tools"
                and learned_controls.is_read(receipts[1].call) and self._may_reuse(turn, receipts[1].call)):
            return learned_controls.first_read_result(turn, receipts[1], SMART_HOME_LIVE.name, prior=receipts[:1])
        return None

    def explicit_command_result(self, turn, receipt):
        if receipt.output.get("action_admitted") is False:
            return None
        if not receipt.call.call_id.startswith(("eva_saved_", "eva_lights_")):
            if self._may_reuse(turn, receipt.call):
                return learned_controls.first_read_result(turn, receipt, SMART_HOME_LIVE.name)
            return None
        if self.explicit_action(turn) != receipt.call:
            return None
        if receipt.call.call_id.startswith("eva_saved_"):
            return learned_controls.result(receipt)
        return house_lights.light_reply(turn, receipt)

    def resident_home_town(self, turn: Any) -> str:
        read = getattr(self._device_context, "home_zone", None)
        if not callable(read) or getattr(turn.audience, "kind", None) != "private_person":
            return ""
        if not self.available_for(turn):
            return ""
        from eva.application.household_head_settings import HouseholdHeadSettings
        from eva.operations.home_zone import zone_town
        try:
            ctx = HouseholdHeadSettings().build_turn_context(
                principal_id=turn.principal_id, conversation_id=turn.conversation_id)
        except (OSError, ValueError, RuntimeError):
            return ""
        if (not ctx["allowed"] or not ctx["member_id"] or ctx["speaker_role"] not in ("gezinshoofd", "gezin")
                or ctx["home_location"] or ctx["person_principal_id"] != turn.principal_id):
            return ""
        return zone_town(read())

    def active_context(self, turn: Any) -> tuple[str, ...]:
        town = self.resident_home_town(turn)
        return (f"Woonplaats van ons huishouden volgens de thuiszone van Home Assistant (BAG): {town}.",) if town else ()

    def conversation_instructions(self, turn: Any, available_names: tuple[str, ...]) -> tuple[str, ...]:
        if SMART_HOME_LIVE.name not in available_names or not self.available_for(turn):
            return ()
        is_verified_owner = self._private_calendar_owner(turn)
        cal_guidance = (
            "De privé-eigenaar voor deze sessie is al door het systeem geverifieerd en gemachtigd. "
            "Gebruik read_calendars direct om alle gekoppelde Home Assistant-agenda's (persoonlijk, gezin, afval) "
            "te lezen (target voor één agenda). Geef voor een periode calendar_date=YYYY-MM-DD/YYYY-MM-DD "
            "in lokale tijd, inclusief beide dagen. Gebruik voor een kalenderweek maandag t/m zondag. "
            "Voor een ver vooruitliggende datum of meer dan 31 dagen kies je één target, tot 731 dagen "
            "per keer en vijf jaar vooruit. Gebruik target=family_calendar voor de ingestelde gezinsagenda. "
            "Kies bij een gericht onderwerp eventueel calendar_query als letterlijk deel van een titel. "
            "Een lege zoekuitkomst sluit anders genoemde afspraken niet uit. "
            "Bij truncated=true is de lijst onvolledig. Kies zo nodig kleinere periodes zonder dubbel te tellen. "
            "Dus weiger NOOIT om een stemherkenningslabel of profielnaam wanneer deze tool beschikbaar is. "
            if is_verified_owner
            else "Vermoed geen privéagenda bij een gedeelde kamer: "
            "kies read_family_calendar alleen voor de gedeelde gezinsagenda. "
        )
        return (
            "Kies uit actuele Home Assistant-acties op basis van de betekenis van de vraag. "
            "Gebruik control_or_read_smart_home direct bij huisstatus: read_climate voor temperatuur, "
            "read_status met optioneel domain (zoals light, weather of sensor) en state (on/off) voor status, "
            "en read_presence voor de geaggregeerde thuisindicatie. Target selecteert een genoemde kamer of entiteit. "
            "Kies voor één actuele meting de exacte bron zodra je die kent. Een gecontroleerde uitlezing "
            "kan bij een volgende zelfstandige vraag naar diezelfde meting automatisch worden hergebruikt. "
            "Gebruik geen effect voor een vraag die alleen leest. Gebruik geen inventaris of achtergrondtaak als "
            "de aangeboden actie de vraag rechtstreeks kan beantwoorden. Kies voor één zelfstandige vraag naar "
            "het plaatselijke weer, de tijd of de kalenderdag eerst operation=read_local_fact, met als target "
            "alleen de passende code uit clock, date, weekday, week, weather, temperature, rain, wind, chance, "
            "amount. Laat ALLE overige velden bij read_local_fact leeg, ook domain en calendar_date. "
            "Eva bepaalt de gevraagde dag uit de actuele vraag en onthoudt de bewezen keuze. "
            "Bij een ontbrekende voorspelling kun je de API-service weather/get_forecasts proberen. "
            "Gebruik geen actuele stand als voorspelling. Een expliciet genoemde andere "
            f"plaats hoort bij een publieke bron, niet bij het weer van thuis. {cal_guidance}"
            "Kies calendar_date als lokale YYYY-MM-DD wanneer om een kalenderdag "
            "wordt gevraagd. Laat de datum alleen leeg bij aankomende afspraken zonder specifieke periode.",
        )

    def contact_reply_allowed(self, turn: Any, receipt: ConversationActionReceipt) -> bool:
        return engine().ha_reply_status(self, turn, receipt, False)

    def can_continue_after(self, turn: Any, receipt: ConversationActionReceipt) -> bool:
        return engine().ha_reply_status(self, turn, receipt, True)

    def reply_guard(self, turn: Any, receipts: tuple[ConversationActionReceipt, ...]):
        if not any(r.call.name == SMART_HOME_LIVE.name for r in receipts):
            return None

        def _guard(text: str) -> str:
            return engine().ha_reply(self, turn, receipts, text)

        return _guard

    def pending(self, turn: Any, *, step_index: int = 0) -> ConversationActionReceipt | None:
        return private_light_recovery.recover(self, turn, step_index, SMART_HOME_LIVE.name)

    def _ha_request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        assert self._ha is not None
        if not path.startswith("/api/"):
            raise ValueError("invalid Home Assistant API path")
        status, _, raw = ha_http_request(
            self._ha.endpoint_url, self._ha.credential, method, path,
            body=payload, timeout=4.5, max_bytes=8_000_000,
        )
        if status == 0:
            raise RuntimeError("Home Assistant unreachable")
        if status >= 400:
            raise error.HTTPError(f"{self._ha.endpoint_url.rstrip('/')}{path}", status, f"HTTP {status}", None, None)  # type: ignore[arg-type]
        return json.loads(raw.decode("utf-8")) if raw else None

    def _catalog(self, domains: str | tuple[str, ...]) -> list[dict[str, Any]] | None:
        catalog = getattr(self._device_context, "catalog", None)
        if callable(catalog):
            try:
                rows = catalog(domains, timeout=0.15)
                return rows if isinstance(rows, list) else None
            except (ConversationConflict, WorkInterrupted):
                raise
            except (OSError, RuntimeError, ValueError):
                pass
        return None

    def _binding_states(self, call: ConversationActionCall) -> list[dict[str, Any]]:
        # Check all possible names in the same domain. Never use a stream
        # snapshot for a write or for its independent readback.
        domain, _, _ = str(call.arguments.get("target") or "").partition(".")
        if self._device_context is not None and domain and learned_controls.is_read(call):
            rows = self._catalog(("light", "switch") if domain in {"light", "switch"} else domain)
            if rows is not None:
                return rows
        return self._fetch_states()

    def _stream_states(self, operation: str, domain: str | None, entity_id: str | None):
        """Use only the admitted read domains. None asks the caller to use fresh REST."""
        if self._device_context is None or operation not in {"read_status", "read_climate"}:
            return None
        domains = (("climate", "sensor", "weather") if operation == "read_climate"
                   else (domain,) if domain else tuple(_READABLE_DOMAINS))
        if entity_id is None:
            return self._catalog(domains[0] if len(domains) == 1 else domains)
        exact = entity_id.partition(".")[0]
        read = getattr(self._device_context, "read_entity", None)
        if exact not in domains or is_forbidden_ha_domain(exact) or not callable(read):
            return None
        try:
            row = read(entity_id)
        except (ConversationConflict, WorkInterrupted):
            raise
        except (OSError, RuntimeError, ValueError):
            return None
        if (isinstance(row, dict) and row.get("entity_id") == entity_id
                and isinstance(row.get("state"), str) and isinstance(row.get("attributes"), dict)):
            return [row]
        return None

    def _fetch_states(self) -> list[dict[str, Any]]:
        rows = self._ha_request("GET", "/api/states")
        if not isinstance(rows, list):
            raise RuntimeError("Home Assistant states response is invalid")
        return [r for r in rows if isinstance(r, dict) and isinstance(r.get("entity_id"), str)]

    def _fetch_entity_state(self, entity_id: str) -> dict[str, Any] | None:
        domain, dot, obj = entity_id.partition(".")
        if not dot or not domain or not obj or is_forbidden_ha_domain(domain):
            return None
        safe_id = f"{domain}.{re.sub(r'[^a-z0-9_]', '', obj.casefold())}"
        try:
            res = self._ha_request("GET", f"/api/states/{parse.quote(safe_id, safe='._')}")
            return res if isinstance(res, dict) else None
        except (ConversationConflict, WorkInterrupted):
            raise
        except error.HTTPError as exc:
            if exc.code in (401, 403):
                raise
            return None
        except Exception:
            return None

    def execute(self, turn: Any, call: Any, *, step_index: int = 0) -> ConversationActionReceipt:
        if call.name != SMART_HOME_LIVE.name or not self.available_for(turn):
            raise ConversationConflict("Smart-home live control is unavailable for this turn")
        args = call.arguments if isinstance(call.arguments, dict) else {}
        properties = SMART_HOME_LIVE.input_schema["properties"]
        op = engine().ha_admit_control(self, turn, args, properties, _READABLE_DOMAINS)

        try:
            return engine().ha_route(self, turn, call, args, step_index, op)
        except AmbiguousHomeTarget:
            return ConversationActionReceipt(call, {"status": "ambiguous_target", "action_admitted": False})
        except (ConversationActionInputRejected, ConversationConflict, WorkInterrupted):
            raise
        except error.HTTPError as exc:
            if exc.code in {401, 403}:
                return ConversationActionReceipt(
                    call,
                    {
                        "status": "authentication_failed",
                        "http_status": int(exc.code),
                        "operation": op,
                        "guidance": "De Home Assistant-toegangstoken wordt geweigerd (HTTP 401/403). Meld eerlijk dat het Long-Lived Access Token in Instellingen vernieuwd moet worden.",
                    },
                )
            return ConversationActionReceipt(call, {"status": "unavailable", "completeness": "unavailable", "operation": op, "http_status": int(exc.code), "reason": "HTTPError"})
        except Exception as exc:
            return ConversationActionReceipt(call, {"status": "unavailable", "completeness": "unavailable", "operation": op, "reason": type(exc).__name__})

    def _calendar(self, turn, call, args, *, family: bool) -> ConversationActionReceipt:
        if family and not self._principal_in_allowlist(turn):
            raise ConversationConflict("The family calendar requires an authorized household principal")
        if not family and not self._private_calendar_owner(turn):
            raise ConversationConflict("Reading all Home Assistant calendars requires verified owner/private household authority")
        assert self._ha is not None
        settings = self._ha
        zone = ZoneInfo(os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC"))
        now = datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00")).astimezone(zone)
        native = engine()
        day, end, limit, needle, query = native.ha_agenda_plan(args, now.date(), family)

        def request(method: str, path: str, timeout: float) -> tuple[int, bytes]:
            status, _, raw = ha_http_request(settings.endpoint_url, settings.credential, method, path,
                                             timeout=timeout, max_bytes=256 * 1024 + 1)
            return status, raw

        if family:
            entity = configured_family_calendar_entity()
            result = read_family_calendar(request, entity_id=entity, now=now, local_day=day, limit=limit)
            return ConversationActionReceipt(call, native.ha_family_result(result, entity))
        selected, missing, period = native.ha_agenda_sources(
            self._ha_request("GET", "/api/calendars"), needle, day, end, zone)
        if "reason" in period:
            return ConversationActionReceipt(call, period)

        def read(eid: str):
            return read_family_calendar(request, entity_id=eid, now=now, local_day=day,
                                        local_end_day=end, limit=limit, overview=True,
                                        targeted_owner=bool(needle), query=query)

        batch = read_calendar_batch(selected, read)
        return ConversationActionReceipt(call, native.ha_agenda_result(period, batch, limit, missing, zone))

    def _switch_lights(self, turn, call, step_index):
        assert self._ha is not None
        request = house_lights.light_request(turn.text)
        assert request is not None
        try:
            registered = house_lights.ordinary_lights(self._ha.endpoint_url, self._ha.credential, request.room)
            before = self._fetch_states()
        except (ConversationConflict, WorkInterrupted, error.HTTPError):
            raise
        except (OSError, RuntimeError, ValueError):
            return learned_controls.missed(call)
        def switch(ids, state):
            if self.explicit_action(turn) != call:
                raise ConversationConflict("Light permission has changed before dispatch")
            private_light_recovery.reserve(self, turn, step_index, {}, state, simple=False)
            service = "turn_on" if state == "on" else "turn_off"
            return self._ha_request("POST", f"/api/services/light/{service}", {"entity_id": ids})
        return house_lights.change_lights(
            call, registered, before, switch, self._fetch_states, self._fetch_entity_state)


_ROOM_SYNONYMS = ROOM_SYNONYMS  # Existing room vocabulary for fast-path integrations.

__all__ = ["SMART_HOME_LIVE", "SmartHomeFastActions"]
