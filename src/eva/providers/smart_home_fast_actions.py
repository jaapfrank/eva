"""Fast 1-step owner/household Home Assistant climate, sensor, light, scene & automation adapter.

Executes bounded, readback-verified LAN Home Assistant reads and everyday controls
in a single foreground step (<50ms LAN round-trip) without hardcoded Dutch templates
or multi-round inventory discovery.
"""

from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import re
import os
from typing import TYPE_CHECKING, Any
from urllib import error, parse
from zoneinfo import ZoneInfo

from eva.application.guest_conversation import guest_turn
from eva.application.cancellation import WorkInterrupted
from eva.providers.home_effects import verify_changes
from eva.providers import house_lights, learned_controls, private_light_recovery
from eva.adapters.connectors.home_assistant_family_calendar import (
    CalendarScopeRequired, calendar_dates, calendar_sort_key, configured_family_calendar_entity,
    read_calendar_batch, read_family_calendar,
)
from eva.adapters.connectors.home_assistant_rooms import (
    ROOM_SYNONYMS,
    ha_http_request,
    normalize_room_tokens as _normalize_room_tokens,
    rank_ha_entities as _rank_ha_entities,
    score_entity_match as _score_entity_match,
)
from eva.application.conversation import (
    ConversationActionCall, ConversationActionInputRejected,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationToolDescriptor,
)
from eva.application.initiative_execution import require_initiative_context
from eva.domain.lean_policy_gate import is_forbidden_ha_domain

if TYPE_CHECKING:
    from eva.providers.home_assistant import HomeAssistantProviderSettings


_READABLE_DOMAINS = frozenset({"climate", "weather", "sensor", "binary_sensor", "light", "switch", "scene", "media_player", "automation", "fan"})
_REDACTED_ATTR_SUBSTRINGS = ("token", "secret", "password", "latitude", "longitude", "gps", "entity_picture")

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

def _normalize_tokens(target: str | None) -> tuple[str, tuple[str, ...]]:
    raw, _, tokens = _normalize_room_tokens(target)
    return raw, tokens


def _matches_entity(row: dict[str, Any], raw_needle: str, tokens: tuple[str, ...]) -> int:
    return _score_entity_match(row, raw_needle, tokens)


def _rank_domain(states: list[dict[str, Any]], prefix: str, raw_needle: str, tokens: tuple[str, ...], *, exclude_unavailable: bool = False) -> list[dict[str, Any]]:
    if raw_needle or not tokens:
        return _rank_ha_entities(
            states,
            prefix,
            raw_needle,
            exclude_unavailable=exclude_unavailable,
            deprioritize_climate_home=True,
        )
    scored = [
        (_score_entity_match(r, raw_needle, tokens), r)
        for r in states
        if str(r["entity_id"]).startswith(prefix)
        and (not exclude_unavailable or str(r.get("state") or "") != "unavailable")
    ]
    scored = [item for item in scored if item[0] > 0]
    scored.sort(key=lambda x: (-x[0], 1 if str(x[1]["entity_id"]) == "climate.home" else 0))
    return [r for _, r in scored]


def _scalar(val: Any) -> Any:
    if isinstance(val, bool) or val is None or isinstance(val, int):
        return val
    if isinstance(val, float):
        return f"{val:g}"
    return val if isinstance(val, str) else str(val)


def _sanitize_source_label(raw_name: str, entity_id: str) -> str:
    domain, _, slug = entity_id.partition(".")
    fname = " ".join((raw_name or "").split())[:80]
    if not fname or fname.casefold() == entity_id.casefold() or (domain and fname.casefold().startswith(f"{domain.casefold()}.")) or "." in fname and fname.casefold().startswith("calendar."):
        fname = " ".join((slug or entity_id).replace("_", " ").split())[:80]
    return fname or "onbekende bron"


def _friendly_source_name(row: dict[str, Any]) -> str:
    raw_attrs = row.get("attributes")
    attrs = raw_attrs if isinstance(raw_attrs, dict) else {}
    return _sanitize_source_label(str(attrs.get("friendly_name") or ""), str(row.get("entity_id") or ""))


def _completeness_level(checked_count: int, unavailable_count: int) -> str:
    if checked_count <= 0:
        return "unavailable"
    return "partial" if unavailable_count > 0 else "complete"


def _match_calendar_scope(calendars: list[tuple[str, str]], target: str) -> list[tuple[str, str]]:
    # Resolve exact ID/name before considering a unique whole-word name fragment.
    by_id = [entry for entry in calendars if target == entry[0].casefold()]
    if by_id:
        return by_id

    def words(value: str) -> str:
        return " ".join(re.findall(r"[^\W_]+", value.casefold()))

    normalized = words(target)
    if not normalized:
        return []
    exact = [entry for entry in calendars if normalized == words(entry[1])]
    return exact or [entry for entry in calendars if f" {normalized} " in f" {words(entry[1])} "]


def _safe_summary(row: dict[str, Any]) -> dict[str, Any]:
    eid = str(row.get("entity_id") or "")
    domain = eid.partition(".")[0]
    raw_attrs = row.get("attributes")
    attrs = raw_attrs if isinstance(raw_attrs, dict) else {}
    out: dict[str, Any] = {"entity_id": eid, "name": str(attrs.get("friendly_name") or eid), "state": str(row.get("state") or "unknown")}
    if domain == "climate":
        out["current_temperature_c"] = _scalar(attrs.get("current_temperature"))
        out["target_temperature_c"] = _scalar(attrs.get("temperature"))
        if attrs.get("hvac_action") is not None:
            out["hvac_action"] = str(attrs["hvac_action"])
        if attrs.get("current_humidity") is not None:
            out["humidity_pct"] = _scalar(attrs["current_humidity"])
    elif domain == "weather":
        out.update(temperature=_scalar(attrs.get("temperature")), humidity_pct=_scalar(attrs.get("humidity")),
                   wind_speed=_scalar(attrs.get("wind_speed")))
        if isinstance(attrs.get("temperature_unit"), str):
            out["temperature_unit"] = attrs["temperature_unit"]
        if attrs.get("temperature_unit") == "°C":
            out["temperature_c"] = out["temperature"]
    elif domain == "sensor":
        if attrs.get("unit_of_measurement"):
            out["unit"] = str(attrs["unit_of_measurement"])
        if attrs.get("device_class"):
            out["device_class"] = str(attrs["device_class"])
    elif domain == "light":
        if isinstance(attrs.get("brightness"), (int, float)) and not isinstance(attrs.get("brightness"), bool):
            out["brightness_pct"] = int(round(float(attrs["brightness"]) * 100.0 / 255.0))
        if attrs.get("color_temp_kelvin") is not None:
            out["color_temp_kelvin"] = _scalar(attrs["color_temp_kelvin"])
    elif domain == "media_player":
        if isinstance(attrs.get("volume_level"), (int, float)) and not isinstance(attrs.get("volume_level"), bool):
            out["volume_pct"] = int(round(float(attrs["volume_level"]) * 100))
        if attrs.get("media_title"):
            out["media_title"] = str(attrs["media_title"])[:80]
        if attrs.get("media_artist"):
            out["media_artist"] = str(attrs["media_artist"])[:80]
        if attrs.get("media_album_name"):
            out["media_album_name"] = str(attrs["media_album_name"])[:80]
        if attrs.get("app_name"):
            out["app_name"] = str(attrs["app_name"])[:48]
    elif domain == "automation" and attrs.get("last_triggered"):
        out["last_triggered"] = str(attrs["last_triggered"])[:32]
    for k in list(out):
        if any(sub in k.casefold() for sub in _REDACTED_ATTR_SUBSTRINGS):
            out.pop(k, None)
    return out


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
        if self._ha is None:
            return False
        principal_id = str(getattr(turn, "principal_id", "") or "")
        if not principal_id or getattr(turn.audience, "principal_id", None) != principal_id:
            return False
        return hashlib.sha256(principal_id.encode("utf-8")).hexdigest() in self._ha.effect_principal_sha256_allowlist

    def _private_calendar_owner(self, turn: Any) -> bool:
        return (getattr(turn.audience, "kind", None) == "private_person"
                and not str(getattr(turn, "conversation_id", "")).startswith("household:guest:")
                and self._principal_in_allowlist(turn))

    def _is_authorized(self, turn: Any, *, write_effect: bool = False) -> bool:
        if guest_turn(turn) or self._ha is None or not self._ha.endpoint_url or not self._ha.credential:
            return False
        if require_initiative_context(turn) is not None or getattr(turn, "project_id", None) is not None:
            return False
        aud_kind = getattr(turn.audience, "kind", None)
        principal_id = str(getattr(turn, "principal_id", "") or "")
        if aud_kind not in {"private_person", "household"} or ":-" in str(getattr(turn, "conversation_id", "")) or not principal_id or getattr(turn.audience, "principal_id", None) != principal_id:
            return False
        in_allowlist = self._principal_in_allowlist(turn)
        if write_effect:
            return bool(self._ha.effects_enabled and in_allowlist)
        if in_allowlist:
            return True
        if aud_kind != "private_person":
            return False
        conv_id = str(getattr(turn, "conversation_id", ""))
        try:
            from eva.application.household_head_settings import HouseholdHeadSettings

            hh = HouseholdHeadSettings()
            if hh.state_file.is_file():
                ctx = hh.build_turn_context(principal_id=principal_id, conversation_id=conv_id)
                return bool(ctx.get("allowed") and ctx.get("speaker_role") in ("gezinshoofd", "gezin"))
        except Exception:
            return False
        return True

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

    def active_context(self, turn: Any) -> tuple[str, ...]:
        _ = turn
        return ()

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
        return (
            receipt.call.name == SMART_HOME_LIVE.name
            and receipt.output.get("status") in {"verified", "partial"}
            and self.available_for(turn)
        )

    def can_continue_after(self, turn: Any, receipt: ConversationActionReceipt) -> bool:
        return (
            receipt.call.name == SMART_HOME_LIVE.name
            and receipt.output.get("status") in {"verified", "partial", "authentication_failed", "target_not_found", "unavailable"}
            and self.available_for(turn)
        )

    def reply_guard(self, turn: Any, receipts: tuple[ConversationActionReceipt, ...]):
        if not any(r.call.name == SMART_HOME_LIVE.name for r in receipts):
            return None

        def _guard(text: str) -> str:
            if not self.available_for(turn):
                raise ConversationConflict("Smart home authority is unavailable")
            for item in receipts:
                if item.call.name == SMART_HOME_LIVE.name and item.output.get("status") == "effect_recovered":
                    if not self._is_authorized(turn, write_effect=True):
                        raise ConversationConflict("Light permission has changed")
                    if item.output.get("external_state_verified") is True:
                        return "Ik heb de verlichting opnieuw gecontroleerd. De gevraagde stand is nu bevestigd."
                    return "De gevraagde stand is niet bevestigd. Ik heb de schakelopdracht niet herhaald."
            if len(receipts) == 1 and receipts[0].call.call_id.startswith("eva_saved_"):
                if receipts[0].output.get("action_admitted") is False:
                    return text
                if not self._may_reuse(turn, receipts[0].call):
                    raise ConversationConflict("Device authority changed")
                return learned_controls.result(receipts[0]) or "Ik heb nog geen bevestiging van het apparaat."
            if len(receipts) == 1 and receipts[0].call.call_id.startswith("eva_lights_"):
                if self.explicit_action(turn) != receipts[0].call:
                    raise ConversationConflict("Light control permission has changed")
                return house_lights.light_reply(turn, receipts[0])
            if any(r.call.name == SMART_HOME_LIVE.name and r.output.get("status") == "effect_unconfirmed"
                   for r in receipts):
                return "Ik heb de stand opnieuw gecontroleerd. De gevraagde wijziging is nog niet bevestigd."
            if self._ha is not None and self._may_reuse(turn, receipts[-1].call):
                learned_controls.learn(turn, self._ha.endpoint_url, receipts, SMART_HOME_LIVE.name)
            return text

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

    def _binding_states(self, call: ConversationActionCall) -> list[dict[str, Any]]:
        # Check all possible names in the same domain. Never use a stream
        # snapshot for a write or for its independent readback.
        domain, _, _ = str(call.arguments.get("target") or "").partition(".")
        if self._device_context is not None and domain and learned_controls.is_read(call):
            try:
                domains = ("light", "switch") if domain in {"light", "switch"} else domain
                return self._device_context.catalog(domains, timeout=0.15)
            except (OSError, RuntimeError, ValueError):
                pass
        return self._fetch_states()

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
        if "operation" not in args or not isinstance(properties, dict) or not set(args).issubset(properties):
            raise ConversationActionInputRejected(("operation",))

        op = str(args.get("operation") or "")
        if op not in {"read_local_fact", "read_climate", "set_climate", "read_status", "read_presence", "read_family_calendar",
                      "read_calendars", "control_lights", "activate_scene", "control_media", "list_or_toggle_automation"}:
            raise ConversationActionInputRejected(("operation",))
        if args.get("calendar_query") is not None and op != "read_calendars":
            raise ConversationActionInputRejected(("calendar_query",))
        if op == "control_media" and (
            args.get("media_action") not in {"play", "pause", "stop", "turn_on", "turn_off", "volume_set"}
            or (args.get("volume_pct") is not None) != (args.get("media_action") == "volume_set")
        ):
            raise ConversationActionInputRejected(("media_action", "volume_pct"))
        auto_act = str(args.get("automation_action") or "list")
        if op == "read_presence" and (
            getattr(turn.audience, "kind", None) != "private_person" or not self._principal_in_allowlist(turn)
        ):
            raise ConversationConflict("Presence requires private household authority")
        if op == "read_calendars" and not self._private_calendar_owner(turn):
            raise ConversationConflict("Reading all Home Assistant calendars requires verified owner/private household authority")
        if op == "read_presence" and any(value is not None for key, value in args.items() if key != "operation"):
            raise ConversationActionInputRejected(("operation",), prompt="Presence only supports aggregate household status.")
        if op == "read_status" and (
            (args.get("domain") is not None and
             (not isinstance(args["domain"], str) or args["domain"] not in _READABLE_DOMAINS))
            or args.get("state") not in (None, "on", "off")
        ):
            raise ConversationActionInputRejected(("domain", "state"))
        if op == "list_or_toggle_automation" and not self._principal_in_allowlist(turn):
            raise ConversationConflict("Automation inventory and control require an authorized household/owner principal")
        if (op in {"set_climate", "control_lights", "activate_scene", "control_media"} or (op == "list_or_toggle_automation" and auto_act != "list")) and not self._is_authorized(turn, write_effect=True):
            raise ConversationConflict("Smart-home write effects require authorized household/owner permission")
        if (op in {"set_climate", "activate_scene", "control_media"} or (op == "list_or_toggle_automation" and auto_act != "list")) and not (self._ha is not None and self._ha.api_enabled):
            raise ConversationConflict("General Home Assistant API is required for this smart-home domain write")

        try:
            if call.call_id.startswith("eva_source_"):
                if not self._may_reuse(turn, call) or not learned_controls.is_read(call):
                    return learned_controls.missed(call)
                source = self._first_source(turn)
                if not source or source[0] != call:
                    return learned_controls.missed(call)
                if op != "read_local_fact":
                    return self._dispatch(call, args, turn=turn, step=step_index, op=op, current=source[1])
            if op == "read_local_fact":
                from eva.providers.local_fact_route import read_fact
                saved = call.call_id.startswith("eva_saved_")
                if saved and self.explicit_action(turn) != call:
                    return learned_controls.missed(call)
                receipt = read_fact(self, turn, call)
                if saved and self._ha is not None and not learned_controls.result(receipt):
                    learned_controls.invalidate(turn, self._ha.endpoint_url, call)
                    return learned_controls.missed(call)
                return receipt
            if (op == "control_lights" and (call.call_id.startswith("eva_lights_")
                    or str(args.get("target") or "").casefold().strip() in {
                        "alle lampen", "alle lichten", "alle verlichting", "alle", "alles", "overal", "all"})):
                # A broad label generated by a model is never sufficient authority.
                if self._ha is None or self.explicit_action(turn) != call:
                    return ConversationActionReceipt(call, {"status": "ambiguous_target", "action_admitted": False})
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
            if op == "read_family_calendar":
                return self._read_family_calendar(turn, call, args)
            if op == "read_calendars":
                return self._read_owner_calendars(turn, call, args)
            if call.call_id.startswith("eva_saved_"):
                if self._ha is None or self.explicit_action(turn) != call:
                    return learned_controls.missed(call)
                try:
                    rows = learned_controls.resolve_rows(turn, self._ha.endpoint_url, call, self._binding_states(call))
                except (ConversationConflict, WorkInterrupted, error.HTTPError):
                    raise
                except (OSError, RuntimeError, ValueError):
                    return learned_controls.missed(call)
                if not rows or self.explicit_action(turn) != call:
                    return learned_controls.missed(call)
                receipt = self._dispatch(call, args, turn=turn, step=step_index, op=op, current=rows)
                if learned_controls.is_read(call) and not learned_controls.result(receipt):
                    learned_controls.invalidate(turn, self._ha.endpoint_url, call)
                    return learned_controls.missed(call)
                return receipt
            return self._dispatch(call, args, turn=turn, step=step_index, op=op)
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

    def _read_family_calendar(self, turn: Any, call: Any, args: dict[str, Any]) -> ConversationActionReceipt:
        if not self._principal_in_allowlist(turn):
            raise ConversationConflict("The family calendar requires an authorized household principal")
        if any(value is not None for key, value in args.items()
               if key not in {"operation", "calendar_date", "calendar_limit"}):
            raise ConversationActionInputRejected(("operation", "calendar_date", "calendar_limit"))
        label = args.get("calendar_date")
        limit = args.get("calendar_limit")
        if (label is not None and (not isinstance(label, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", label))
                or limit is not None and (type(limit) is not int or not 1 <= limit <= 5)):
            raise ConversationActionInputRejected(("calendar_date", "calendar_limit"))
        try:
            local_day = date.fromisoformat(label) if isinstance(label, str) else None
        except ValueError:
            raise ConversationActionInputRejected(("calendar_date",)) from None
        assert self._ha is not None
        settings = self._ha

        def request(method: str, path: str, timeout: float) -> tuple[int, bytes]:
            status, _, raw = ha_http_request(settings.endpoint_url, settings.credential, method, path,
                                             timeout=timeout, max_bytes=256 * 1024 + 1)
            return status, raw

        now = datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00")).astimezone(
            ZoneInfo(os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC")))
        if local_day is not None and abs((local_day - now.date()).days) > 31:
            raise ConversationActionInputRejected(("calendar_date",))
        fam_entity = configured_family_calendar_entity()
        result = read_family_calendar(request, entity_id=fam_entity, now=now,
                                      local_day=local_day, limit=(1 if local_day is None else 5) if limit is None else limit)
        fam_label = _sanitize_source_label("", fam_entity) if fam_entity else ""
        fam_out: dict[str, Any] = {
            "status": "verified" if result["ok"] else "unavailable",
            "completeness": "complete" if result["ok"] else "unavailable",
            "sources_checked": [fam_label] if result["ok"] and fam_label else [],
            "sources_unavailable": [fam_label] if not result["ok"] and fam_label else [],
            "operation": "read_family_calendar",
            **result,
        }
        return ConversationActionReceipt(call, fam_out)

    def _read_owner_calendars(self, turn: Any, call: Any, args: dict[str, Any]) -> ConversationActionReceipt:
        if not self._private_calendar_owner(turn):
            raise ConversationConflict("Reading all Home Assistant calendars requires verified owner/private household authority")
        if any(value is not None for key, value in args.items()
               if key not in {"operation", "calendar_date", "calendar_limit", "calendar_query", "target"}):
            raise ConversationActionInputRejected(("operation", "calendar_date", "calendar_limit", "target"))
        limit, raw_target = args.get("calendar_limit"), args.get("target")
        if (limit is not None and (type(limit) is not int or not 1 <= limit <= 15)
                or raw_target is not None and (not isinstance(raw_target, str) or len(raw_target) > 120)):
            raise ConversationActionInputRejected(("calendar_date", "calendar_limit", "target"))
        zone = ZoneInfo(os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC"))
        now = datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00")).astimezone(zone)
        raw_needle, _ = _normalize_tokens(raw_target)
        query = args.get("calendar_query")
        if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 80):
            raise ConversationActionInputRejected(("calendar_query",))
        try:
            local_day, last_day = calendar_dates(args.get("calendar_date"), now.date(),
                                                 targeted_owner=bool(raw_needle))
            if query and not raw_needle:
                raise CalendarScopeRequired()
        except CalendarScopeRequired:
            raise ConversationActionInputRejected(("target",), prompt=(
                "Behoud de gevraagde periode. Kies één agenda als target en probeer opnieuw. "
                "Gebruik family_calendar voor de ingestelde gezinsagenda. Vraag alleen bij twijfel welke agenda."
            )) from None
        except ValueError:
            raise ConversationActionInputRejected(("calendar_date",), prompt=(
                "Controleer de datums en de volgorde. Splits lange periodes in maximaal 731 dagen per agenda. "
                "Zoeken kan tot 31 dagen terug en vijf jaar vooruit."
            )) from None
        period = ({"start_date": local_day.isoformat(), "end_date": last_day.isoformat(), "timezone": zone.key}
                  if local_day and last_day else {"local_date": local_day.isoformat()} if local_day else {})
        raw_cals = self._ha_request("GET", "/api/calendars")
        if not isinstance(raw_cals, list):
            return ConversationActionReceipt(call, {
                "status": "unavailable", "completeness": "unavailable", "operation": "read_calendars",
                "ok": False, "reason": "invalid_calendar_list", "sources_checked": [],
                "sources_unavailable": [], "events": [], **period,
            })
        valid_cals: list[tuple[str, str]] = []
        for row in raw_cals:
            if not isinstance(row, dict):
                continue
            eid = configured_family_calendar_entity(str(row.get("entity_id") or ""))
            if not eid:
                continue
            cname = _sanitize_source_label(str(row.get("name") or ""), eid)
            valid_cals.append((eid, cname))
        selected = valid_cals
        if raw_needle:
            if raw_needle == "family_calendar":
                family = configured_family_calendar_entity()
                selected = [entry for entry in valid_cals if entry[0] == family]
            else:
                selected = _match_calendar_scope(valid_cals, raw_needle)
            if len(selected) != 1:
                return ConversationActionReceipt(call, {
                    "status": "target_not_found",
                    "completeness": "unavailable",
                    "operation": "read_calendars",
                    "ok": False,
                    "reason": "ambiguous_target" if selected else "unknown_target", **period,
                    "sources_checked": [],
                    "sources_unavailable": [],
                    "events": [],
                })
        not_checked_count = max(0, len(selected) - 12) + (0 if raw_needle else len(raw_cals) - len(valid_cals))
        assert self._ha is not None
        settings = self._ha

        def request(method: str, path: str, timeout: float) -> tuple[int, bytes]:
            status, _, raw = ha_http_request(settings.endpoint_url, settings.credential, method, path,
                                             timeout=timeout, max_bytes=256 * 1024 + 1)
            return status, raw

        eff_limit = limit or (15 if last_day else 10 if local_day else 5)
        combined: list[dict[str, Any]] = []
        checked_names: list[str] = []
        failed_names: list[str] = []
        any_truncated = False
        def read(eid: str):
            return read_family_calendar(request, entity_id=eid, now=now, local_day=local_day,
                                        local_end_day=last_day, limit=eff_limit, overview=True,
                                        targeted_owner=bool(raw_needle), query=query or "")
        for cname, res in read_calendar_batch(selected[:12], read):
            any_truncated = any_truncated or bool(res.get("truncated"))
            if res.get("ok"):
                checked_names.append(cname)
                for ev in res.get("events") or []:
                    combined.append({**ev, "calendar": cname})
            else:
                failed_names.append(cname)
        combined.sort(key=lambda item: calendar_sort_key(item, zone))
        truncated = any_truncated or len(combined) > eff_limit
        completeness = ("partial" if truncated else
                        _completeness_level(len(checked_names), len(failed_names) + not_checked_count))
        output: dict[str, Any] = {
            "status": "verified" if completeness == "complete" else completeness,
            "completeness": completeness, "ok": completeness == "complete",
            "operation": "read_calendars", "operation_kind": "read", **period,
            "calendars_checked": checked_names, "sources_checked": checked_names,
            "sources_unavailable": failed_names, "sources_not_checked_count": not_checked_count,
            "events": combined[:eff_limit], "truncated": truncated,
        }
        return ConversationActionReceipt(call, output)

    def _dispatch(self, call: Any, args: dict[str, Any], *, turn, step, op: str, current=None) -> ConversationActionReceipt:
        raw_needle, tokens = _normalize_tokens(args.get("target"))
        exact = re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", raw_needle)
        if (current is None and exact and op in {"read_status", "read_climate"}
                and raw_needle.partition(".")[0] in _READABLE_DOMAINS):
            item = self._fetch_entity_state(raw_needle)
            if (item and item.get("entity_id") == raw_needle and isinstance(item.get("state"), str)
                    and isinstance(item.get("attributes"), dict)):
                current = [item]
        states = self._fetch_states() if current is None else current
        if exact and op in {"read_status", "read_climate", "control_lights", "set_climate", "activate_scene",
                            "control_media", "list_or_toggle_automation"}:
            states = [r for r in states if r["entity_id"] == raw_needle]

        if op == "read_climate":
            climates, temp_sensors, weather_items, unavailable_sources = [], [], [], []
            outdoor_overview = raw_needle in {"", "buiten", "weer", "het weer"}
            for row in states:
                eid = str(row["entity_id"])
                dom = eid.partition(".")[0]
                if dom not in {"climate", "sensor", "weather"}:
                    continue
                is_unavail = str(row.get("state") or "") in {"unavailable", "unknown", ""}
                score = _matches_entity(row, raw_needle, tokens)
                if dom == "climate" and score > 0:
                    if is_unavail:
                        unavailable_sources.append(_friendly_source_name(row))
                    else:
                        climates.append((score, _safe_summary(row)))
                elif dom == "weather" and (outdoor_overview or score > 0):
                    if is_unavail:
                        unavailable_sources.append(_friendly_source_name(row))
                    else:
                        weather_items.append(_safe_summary(row))
                elif dom == "sensor" and score > 0:
                    attrs = row["attributes"] if isinstance(row.get("attributes"), dict) else {}
                    unit, dcls = str(attrs.get("unit_of_measurement") or ""), str(attrs.get("device_class") or "")
                    if (dcls in {"temperature", "humidity"} or "°c" in unit.casefold() or unit == "%") and "cpu" not in eid and "processor" not in eid and "battery" not in dcls:
                        if is_unavail:
                            unavailable_sources.append(_friendly_source_name(row))
                        else:
                            temp_sensors.append((score, _safe_summary(row)))
            climates.sort(key=lambda x: (-x[0], x[1]["name"]))
            temp_sensors.sort(key=lambda x: (-x[0], x[1]["name"]))
            climate_zones = [x[1] for x in climates[:8]]
            sensor_list = [x[1] for x in temp_sensors[:8]]
            weather_list = weather_items[:2]
            checked_sources = [
                _sanitize_source_label(str(item.get("name") or ""), str(item.get("entity_id") or ""))
                for item in (*climate_zones, *sensor_list, *weather_list)
            ][:12]
            readable_count = len(climate_zones) + len(sensor_list) + len(weather_list)
            completeness = _completeness_level(readable_count, len(unavailable_sources))
            status = (
                "target_not_found"
                if raw_needle and not readable_count and not unavailable_sources
                else ("verified" if completeness == "complete" else completeness)
            )
            climate_out: dict[str, Any] = {
                "status": status,
                "completeness": completeness,
                "operation": "read_climate",
                "target": raw_needle or "huis",
                "climate_zones": climate_zones,
                "sensors": sensor_list,
                "outdoor_weather": weather_list,
                "sources_checked": checked_sources,
                "unavailable_count": len(unavailable_sources),
                "sources_unavailable": unavailable_sources[:12],
            }
            if len(temp_sensors) > len(sensor_list) or len(climates) > len(climate_zones) or len(weather_items) > len(weather_list):
                climate_out["truncated"] = True
            return ConversationActionReceipt(call, climate_out)

        if op == "set_climate":
            raw_temp, hvac_mode = args.get("temperature_c"), args.get("hvac_mode")
            if raw_temp is None and hvac_mode is None:
                raise ConversationActionInputRejected(("temperature_c",))
            parsed_temp: float | None = None
            if raw_temp is not None:
                if isinstance(raw_temp, bool) or not isinstance(raw_temp, (int, float, str)):
                    raise ConversationActionInputRejected(("temperature_c",))
                try:
                    parsed_temp = float(str(raw_temp).strip().replace("°C", "").replace("°", "").replace(",", ".").strip())
                except ValueError:
                    raise ConversationActionInputRejected(("temperature_c",)) from None
                if not 10.0 <= parsed_temp <= 26.0:
                    raise ConversationActionInputRejected(("temperature_c",))
            candidates = _rank_domain(states, "climate.", raw_needle, tokens)
            if not candidates:
                return ConversationActionReceipt(call, {"status": "target_not_found", "available_climate_zones": [_safe_summary(r) for r in states if str(r["entity_id"]).startswith("climate.")]})
            chosen_id = str(candidates[0]["entity_id"])
            commands: list[tuple[str, dict[str, Any]]] = []
            if hvac_mode is not None:
                if hvac_mode not in {"heat", "off", "auto", "cool"}:
                    raise ConversationActionInputRejected(("hvac_mode",))
                commands.append(("/api/services/climate/set_hvac_mode", {"entity_id": chosen_id, "hvac_mode": hvac_mode}))
            if parsed_temp is not None:
                commands.append(("/api/services/climate/set_temperature", {"entity_id": chosen_id, "temperature": round(parsed_temp * 2.0) / 2.0}))
            return verify_changes(self, call, candidates[:1], commands, _safe_summary, "climate")

        if op == "read_presence":
            # Never return a person's name, zone, coordinates or tracker attributes.
            indications = [r.get("state") for r in states if str(r["entity_id"]).startswith("person.")]
            at_home = indications.count("home")
            unknown = sum(not isinstance(v, str) or v in {"unknown", "unavailable", ""} for v in indications)
            known_count = len(indications) - unknown
            completeness = "unavailable" if known_count <= 0 else ("partial" if unknown > 0 else "complete")
            status = "unavailable" if known_count <= 0 else ("partial" if unknown > 0 else "verified")
            return ConversationActionReceipt(call, {
                "status": status,
                "completeness": completeness,
                "operation": op, "tracked_people": len(indications), "home_indications": at_home,
                "unknown_indications": unknown, "coverage": "configured_person_entities_only",
            })

        if op == "read_status":
            domain, state_filter = args.get("domain"), args.get("state")
            matched = []
            for row in states:
                row_domain = str(row["entity_id"]).partition(".")[0]
                if row_domain not in _READABLE_DOMAINS or (domain is not None and row_domain != domain):
                    continue
                score = _matches_entity(row, raw_needle, tokens) if raw_needle else 1
                if score > 0:
                    matched.append((score, row))
            known = [(score, row) for score, row in matched
                     if row.get("state") and row["state"] not in ("unknown", "unavailable")]
            unavailable_rows = [row for _, row in matched if not row.get("state") or row["state"] in ("unknown", "unavailable")]
            unavailable_names = [_friendly_source_name(row) for row in unavailable_rows[:12]]
            selected = [(score, row) for score, row in known
                        if state_filter is None or row["state"] == state_filter]
            selected.sort(key=lambda item: (-item[0], item[1]["entity_id"]))
            completeness = "unavailable" if not matched or not known else ("partial" if unavailable_rows else "complete")
            status = "target_not_found" if not matched else ("verified" if completeness == "complete" else completeness)
            status_out: dict[str, Any] = {
                "status": status,
                "completeness": completeness,
                "operation": op, "target": raw_needle or "huis", "domain": domain,
                "state_filter": state_filter, "matched_count": len(matched),
                "unknown_count": len(unavailable_rows), "matching_state_count": len(selected),
                "sources_checked": [_friendly_source_name(row) for _, row in known[:20]],
                "sources_unavailable": unavailable_names,
                "entities": [_safe_summary(row) for _, row in selected[:20]],
            }
            return ConversationActionReceipt(call, status_out)

        if op == "control_lights":
            if not raw_needle:
                raise ConversationActionInputRejected(("target",))
            desired = str(args.get("state") or "on")
            bri, kelvin, rgb = args.get("brightness_pct"), args.get("color_temp_kelvin"), args.get("rgb_color")
            dim = bri is not None or kelvin is not None or rgb is not None
            if desired not in {"on", "off", "toggle"} or dim and desired != "on":
                raise ConversationActionInputRejected(("state",))
            if bri is not None and (type(bri) is not int or not 1 <= bri <= 100):
                raise ConversationActionInputRejected(("brightness_pct",))
            if kelvin is not None and (type(kelvin) is not int or not 2000 <= kelvin <= 6500):
                raise ConversationActionInputRejected(("color_temp_kelvin",))
            if rgb is not None and (kelvin is not None or not isinstance(rgb, list) or len(rgb) != 3
                                    or not all(type(c) is int and 0 <= c <= 255 for c in rgb)):
                raise ConversationActionInputRejected(("rgb_color",))
            hits = [
                (_matches_entity(r, raw_needle, tokens), r)
                for r in states
                if str(r["entity_id"]).partition(".")[0] in {"light", "switch"}
                and not ("led_ring" in str(r["entity_id"]) and "ring" not in raw_needle)
            ]
            hits = [h for h in hits if h[0] > 0]
            if not hits:
                return ConversationActionReceipt(call, {"status": "target_not_found", "target": raw_needle})
            hits.sort(key=lambda x: -x[0])
            exact = [r for sc, r in hits if sc >= 100]
            selected = exact or [r for sc, r in hits if sc >= max(15, hits[0][0] - 15)]
            if not selected or len(selected) > 8:
                return ConversationActionReceipt(call, {"status": "ambiguous_target", "target": raw_needle})
            if any(r.get("state") not in {"on", "off"} for r in selected):
                return ConversationActionReceipt(call, {"status": "unavailable", "operation": op, "action_admitted": False})
            entity_ids = [str(r["entity_id"]) for r in selected]
            svc = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}.get(desired, "turn_on")
            assert self._ha is not None
            if not self._ha.api_enabled and (svc not in {"turn_on", "turn_off"} or bri is not None or kelvin is not None or rgb is not None or not all(f"{eid}:{svc}" in self._ha.effect_allowlist for eid in entity_ids)):
                raise ConversationConflict("Target light/switch effect is outside the configured allowlist")
            light_ids = [e for e in entity_ids if e.startswith("light.")]
            switch_ids = [e for e in entity_ids if e.startswith("switch.")]
            if dim and switch_ids:
                raise ConversationActionInputRejected(("target",))
            commands = []
            if light_ids:
                payload: dict[str, Any] = {"entity_id": light_ids}
                for key in ("brightness_pct", "color_temp_kelvin", "rgb_color"):
                    if args.get(key) is not None:
                        payload[key] = args[key]
                commands.append((f"/api/services/light/{svc}", payload))
            if switch_ids:
                commands.append((f"/api/services/switch/{svc}", {"entity_id": switch_ids}))
            private_light_recovery.reserve(self, turn, step,
                {row["entity_id"]: row["state"] for row in selected}, desired,
                simple=bri is None and kelvin is None and rgb is None)
            return verify_changes(self, call, selected, commands, _safe_summary, "entities", service=svc)

        if op == "activate_scene":
            if not raw_needle:
                raise ConversationActionInputRejected(("target",))
            scenes = _rank_domain(states, "scene.", raw_needle, tokens)
            if not scenes:
                options: dict[str, Any] = {"status": "target_not_found",
                    "available_scenes": [_safe_summary(r) for r in states if str(r["entity_id"]).startswith("scene.")][:12]}
                return ConversationActionReceipt(call, options)
            chosen = str(scenes[0]["entity_id"])
            return verify_changes(self, call, scenes[:1], [
                ("/api/services/scene/turn_on", {"entity_id": chosen})], _safe_summary, "scene")

        if op == "control_media":
            if not raw_needle:
                raise ConversationActionInputRejected(("target",))
            players = _rank_domain(states, "media_player.", raw_needle, tokens, exclude_unavailable=True)
            if not players:
                return ConversationActionReceipt(call, {"status": "target_not_found", "target": raw_needle})
            chosen_mp = str(players[0]["entity_id"])
            svc_name = {"play": "media_play", "pause": "media_pause", "stop": "media_stop", "turn_on": "turn_on", "turn_off": "turn_off", "volume_set": "volume_set"}[str(args["media_action"])]
            mp_payload: dict[str, Any] = {"entity_id": chosen_mp}
            if svc_name == "volume_set":
                vol = args.get("volume_pct")
                if not isinstance(vol, int) or isinstance(vol, bool) or not 0 <= vol <= 100:
                    raise ConversationActionInputRejected(("volume_pct",))
                mp_payload["volume_level"] = round(vol / 100.0, 2)
            return verify_changes(self, call, players[:1], [
                (f"/api/services/media_player/{svc_name}", mp_payload)], _safe_summary, "media_player", action=svc_name)

        auto_action = str(args.get("automation_action") or "list")
        autos = [r for r in states if str(r["entity_id"]).startswith("automation.")]
        if auto_action == "list":
            filtered = _rank_domain(autos, "automation.", raw_needle, tokens) if raw_needle else autos
            return ConversationActionReceipt(call, {"status": "verified", "operation": "list_or_toggle_automation", "automations": [_safe_summary(r) for r in filtered[:24]]})
        if not raw_needle:
            raise ConversationActionInputRejected(("target",))
        matched_autos = _rank_domain(autos, "automation.", raw_needle, tokens)
        if not matched_autos:
            return ConversationActionReceipt(call, {"status": "target_not_found", "available_automations": [_safe_summary(r) for r in autos[:16]]})
        chosen_auto = str(matched_autos[0]["entity_id"])
        if auto_action not in {"turn_on", "turn_off", "toggle", "trigger"}:
            raise ConversationActionInputRejected(("automation_action",))
        return verify_changes(self, call, matched_autos[:1], [
            (f"/api/services/automation/{auto_action}", {"entity_id": chosen_auto})],
            _safe_summary, "automation", automation_action=auto_action)


_ROOM_SYNONYMS = ROOM_SYNONYMS  # Existing room vocabulary for fast-path integrations.

__all__ = ["SMART_HOME_LIVE", "SmartHomeFastActions"]
