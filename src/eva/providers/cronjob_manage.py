"""Core-native conversational tool `cronjob_manage` for EvaHeartbeat (#101).

Strictly fail-closed RBAC bound to verified `turn.principal_id` against
`PersonDirectory` (`HouseholdHeadSettings`), never letting `conversation_id`
escalate a non-owner principal, and locking `agentmail` triggers strictly to
the verified AgentMail owner principal.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, cast

from eva.contracts.base import JsonValue
from eva.application.initiative_execution import current_initiative
from eva.application.resident_attention import ResidentAttentionPolicy, _inside_quiet_hours

from eva.adapters.postgres.heartbeat_claim import latest_outcome, spent_once
from eva.adapters.postgres.household_triggers import (
    HouseholdTrigger,
    HouseholdTriggerStore,
    VALID_EXECUTION_MODES,
    VALID_TRIGGER_KINDS,
)
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationToolDescriptor,
    ConversationTurn,
)
from eva.application.cron_schedule import (
    configured_timezone,
    next_cron_fire_utc,
    parse_cron_expression,
    resolve_timezone,
)
from eva.application.eva_heartbeat import MAX_AGENT_TOKENS

CRONJOB_MANAGE_ACTION = "cronjob_manage"
_REMOTE_FAMILY_ALLOWED_KINDS = frozenset({"cron", "one_shot", "calendar", "webhook"})
_MAX_MATCH_CONFIG_BYTES = 2048

CRONJOB_MANAGE_DESCRIPTOR = ConversationToolDescriptor(
    CRONJOB_MANAGE_ACTION,
    "Beheer timers, terugkerende cron-taken, e-mail/agenda-triggers en optionele "
    "thuiskomst- of smart-home-herinneringen via EvaHeartbeat (per persoon). "
    "Verplaats een bestaande timer met update, trigger_id en fire_at (one_shot) of cron_expr (cron). "
    "Behoud de ontvanger, inhoud en pauzestand. Gebruik one_shot voor een afgesproken oefenmoment of huiswerkherinnering. Geef in message het "
    "vak, het concrete doel en zo nodig een eerste oefenvraag. Voor calendar filtert match_config.keyword "
    "de afspraak en bepaalt lead_minutes de voorsprong. Gebruik {summary} in message voor het onderwerp. "
    "Verzin geen toetsdatum. Een herinnering plannen is geen bewijs van aflevering.",
    cast(
        dict[str, JsonValue],
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["add", "list", "update", "pause", "resume", "remove"]},
                "trigger_id": {"type": "string", "maxLength": 64},
                "name": {"type": "string", "maxLength": 160},
                "trigger_kind": {"type": "string", "enum": sorted(VALID_TRIGGER_KINDS)},
                "execution_mode": {"type": "string", "enum": sorted(VALID_EXECUTION_MODES)},
                "timezone_name": {"type": "string", "maxLength": 64},
                "cron_expr": {"type": "string", "maxLength": 100},
                "fire_at": {"type": "string", "description": "ISO-8601 tijdstip met tijdzone voor one_shot timers.", "maxLength": 64},
                "message": {"type": "string", "maxLength": 800},
                "prompt": {"type": "string", "maxLength": 800},
                "max_tokens": {"type": "integer", "minimum": 32, "maximum": MAX_AGENT_TOKENS},
                "target_member": {"type": "string", "description": "Optionele naam van een gezinslid (alleen gezinshoofd).", "maxLength": 80},
                "match_config": {"type": "object"},
            },
            "required": ["action"],
        },
    ),
    "Bevestig kort de aangemaakte, verplaatste, gepauzeerde, hervatte of verwijderde trigger met naam en eerstvolgende tijdstip.",
)


_WORK_GUIDANCE = (
    "Deze timer geeft alleen een herinnering. Gebruik voor uit te voeren opdrachten "
    "schedule_digital_work als die voor deze persoon beschikbaar is. "
    "Maak daarvoor geen vervangende herinnering."
)


def cronjob_descriptor(agent_available: bool) -> ConversationToolDescriptor:
    if agent_available:
        return CRONJOB_MANAGE_DESCRIPTOR
    schema = dict(CRONJOB_MANAGE_DESCRIPTOR.input_schema)
    properties = dict(cast(dict[str, JsonValue], schema["properties"]))
    for key in ("prompt", "max_tokens"):
        properties.pop(key)
    properties["execution_mode"] = {"type": "string", "enum": ["deterministic"]}
    schema["properties"] = properties
    return replace(
        CRONJOB_MANAGE_DESCRIPTOR, input_schema=schema,
        description=CRONJOB_MANAGE_DESCRIPTOR.description + " " + _WORK_GUIDANCE,
        completion_guidance="Bevestig alleen de planning. Alleen last_outcome=delivered bevestigt aflevering.",
    )


def _serialize_trigger(trig: HouseholdTrigger, now: datetime) -> dict[str, Any]:
    return {
        "trigger_id": trig.trigger_id,
        "principal_id": trig.principal_id,
        "name": trig.name,
        "trigger_kind": trig.trigger_kind,
        "execution_mode": trig.execution_mode,
        "status": trig.status,
        "timezone_name": trig.timezone_name,
        "cron_expr": trig.cron_expr,
        "fire_at": None if trig.fire_at is None else trig.fire_at.isoformat(),
        "fire_count": trig.fire_count,
        "last_outcome": latest_outcome(trig, now),
        **({"last_condition": {key: trig.match_config["_condition"][key] for key in ("status", "checked_at")}}
           if "_condition" in trig.match_config else {}),
        "last_fired_at": None if trig.last_fired_at is None else trig.last_fired_at.isoformat(),
    }


def _parse_iso_utc(raw: str, tz_name: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    if "T" not in cleaned and " " not in cleaned:
        raise ValueError("Geef ook de kloktijd op")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=resolve_timezone(tz_name))
        if (dt.utcoffset() != dt.replace(fold=1).utcoffset()
                or dt.astimezone(timezone.utc).astimezone(dt.tzinfo) != dt):
            raise ValueError("De lokale kloktijd bestaat niet of komt dubbel voor. Controleer de UTC-offset.")
    return dt.astimezone(timezone.utc)


def _validate_match_config(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConversationConflict("match_config moet een JSON-object zijn")
    cleaned = {k: v for k, v in raw.items() if isinstance(k, str) and not k.startswith("_")}
    try:
        encoded = json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ConversationConflict("match_config is niet geldig serialiseerbaar") from exc
    if len(encoded) > _MAX_MATCH_CONFIG_BYTES:
        raise ConversationConflict("match_config is te groot")
    if "for_seconds" in cleaned:
        fs = cleaned["for_seconds"]
        if isinstance(fs, bool) or not isinstance(fs, (int, float)) or not (0 <= float(fs) <= 86_400):
            raise ConversationConflict("for_seconds moet tussen 0 en 86400 seconden liggen")
    if "lead_minutes" in cleaned:
        lm = cleaned["lead_minutes"]
        if isinstance(lm, bool) or not isinstance(lm, int) or not (1 <= lm <= 1440):
            raise ConversationConflict("lead_minutes moet tussen 1 en 1440 minuten liggen")
    return cleaned


class CronjobManageConversation:
    """Core external tool handler for `cronjob_manage` backed by `HouseholdTriggerStore`."""

    action_names = (CRONJOB_MANAGE_ACTION,)

    def __init__(
        self,
        store: HouseholdTriggerStore,
        *,
        settings_dir: Path | None = None,
        agentmail_owner_principal_id: str | None = None,
        clock: Any = None,
        agent_available: bool = False,
        attention_policy: ResidentAttentionPolicy | None = None,
    ) -> None:
        self.store = store
        self._agent_available = agent_available
        self._attention_policy = attention_policy
        self._settings_dir = settings_dir
        self._agentmail_owner_principal_id = (agentmail_owner_principal_id or "").strip() or None
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _timer_conflict(self, call, when: datetime, now: datetime) -> ConversationActionReceipt | None:
        def declined(reason, answer):
            return ConversationActionReceipt(call, {"status": "invalid_input", "action_admitted": False,
                "time_conflict": reason, "answer": answer})

        if when < now - timedelta(seconds=60):
            return declined("past", "Dat tijdstip is al voorbij. Wanneer zal ik je eraan herinneren?")
        policy = self._attention_policy
        if policy is None:
            return None
        local = when.astimezone(resolve_timezone(policy.timezone_name))
        if _inside_quiet_hours(local.time(), policy.quiet_start, policy.quiet_end):
            day = local.date() + timedelta(days=int(local.time() >= policy.quiet_start))
            alternative = datetime.combine(day, policy.quiet_end, tzinfo=local.tzinfo)
            return declined("quiet", f"Om {local:%H.%M} valt de herinnering in de nachtrust. "
                            f"Zal ik de herinnering op {alternative:%d-%m om %H.%M} zetten?")
        return None

    def _reschedule(self, call, trigger: HouseholdTrigger, args, now: datetime) -> ConversationActionReceipt:
        if trigger.trigger_kind not in {"one_shot", "cron"} or trigger.status not in {"active", "paused"}:
            raise ConversationConflict("Alleen een actieve of gepauzeerde tijdherinnering kan worden verplaatst")
        if any(fire["state"] in {"claimed", "executing", "executed"}
               for fire in trigger.match_config.get("_fires", ())):
            raise ConversationConflict("De herinnering wordt al verwerkt. Controleer eerst de aflevering.")
        recurring = trigger.trigger_kind == "cron"
        field = "cron_expr" if recurring else "fire_at"
        allowed = {"action", "trigger_id", "timezone_name", field}
        raw = args.get(field)
        zone = args.get("timezone_name") if args.get("timezone_name") is not None else trigger.timezone_name
        if (any(k not in allowed and v is not None for k, v in args.items())
                or not isinstance(raw, str) or not raw.strip() or len(raw) > (100 if recurring else 64)
                or not isinstance(zone, str) or not zone.strip() or len(zone) > 64):
            raise ConversationConflict(f"Geef alleen trigger_id, {field} en eventueel timezone_name op")
        zone = zone.strip()
        expr = raw.strip() if recurring else None
        try:
            resolve_timezone(zone)
            when = (next_cron_fire_utc(expr, zone, now) if expr is not None
                    else _parse_iso_utc(raw, zone))
        except (ValueError, OverflowError) as exc:
            raise ConversationConflict(f"Ongeldig tijdstip: {exc}") from None
        if not recurring:
            issue = self._timer_conflict(call, when, now)
            if issue:
                return issue
            if when <= now:
                raise ConversationConflict("Kies een nieuw tijdstip in de toekomst")
        updated = self.store.reschedule(trigger, fire_at=when, cron_expr=expr, timezone_name=zone, now=now)
        if updated is None:
            raise ConversationConflict("De herinnering is intussen gewijzigd. Lees de planning opnieuw.")
        return ConversationActionReceipt(call, {"status": "updated", "trigger": _serialize_trigger(updated, now)})

    def _load_members(self) -> list[dict[str, Any]]:
        if self._settings_dir is None:
            return []
        from eva.application.household_head_settings import HouseholdHeadSettings

        hh = HouseholdHeadSettings(self._settings_dir)
        if not hh.state_file.is_file():
            return []
        members = (hh.status() or {}).get("members") or []
        return [m for m in members if isinstance(m, dict)]

    def _resolve_caller(self, turn: ConversationTurn) -> tuple[str, str]:
        """Strictly resolve `(speaker_role, canonical_principal_id)` by `turn.principal_id` (fail-closed)."""
        if turn.observation_binding is not None:
            raise ConversationConflict("Triggers zijn niet beschikbaar voor passieve observaties")
        clean_pid = (turn.principal_id or "").strip()
        if not clean_pid:
            raise ConversationConflict("Onbekende aanroeper voor triggers")
        try:
            members = self._load_members()
        except Exception as exc:
            raise ConversationConflict("PersonDirectory is momenteel niet leesbaar") from exc
        if not members:
            raise ConversationConflict("PersonDirectory is niet geconfigureerd")
        matched = next(
            (m for m in members if str(m.get("principal_id") or "").strip() == clean_pid),
            None,
        )
        if matched is None:
            raise ConversationConflict("Onbekende gebruiker in PersonDirectory")
        if str(matched.get("status") or "") != "active":
            raise ConversationConflict("Deze koppeling is gepauzeerd door het gezinshoofd")
        role = str(matched.get("role") or "gast")
        canonical_pid = str(matched.get("principal_id") or clean_pid).strip()
        return role, canonical_pid

    def _resolve_target_principal(self, caller_role: str, caller_pid: str, target_member: str | None) -> str:
        if not target_member or not target_member.strip():
            return caller_pid
        if caller_role != "gezinshoofd":
            raise ConversationConflict("Alleen het gezinshoofd mag triggers voor een ander gezinslid instellen")
        needle = target_member.strip().lower()
        candidates = []
        for member in self._load_members():
            if str(member.get("status") or "") != "active":
                continue
            names = {
                str(member.get("display_name") or "").strip().lower(),
                str(member.get("member_id") or "").strip().lower(),
                str(member.get("principal_id") or "").strip().lower(),
            }
            if needle in names and member.get("principal_id"):
                candidates.append(str(member["principal_id"]).strip())
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            raise ConversationConflict("Meer dan één actief gezinslid heeft deze naam")
        raise ConversationConflict(f"Onbekend actief gezinslid voor trigger: {target_member}")

    def available_for(self, turn: ConversationTurn) -> bool:
        try:
            role, _ = self._resolve_caller(turn)
        except ConversationConflict:
            return False
        return role in ("gezinshoofd", "gezin", "familie_extern")

    def pending(self, turn: ConversationTurn) -> None:
        return None

    @staticmethod
    def contact_reply_allowed(turn: ConversationTurn, receipt: ConversationActionReceipt) -> bool:
        return receipt.call.name == CRONJOB_MANAGE_ACTION

    def can_continue_after(self, turn: ConversationTurn, receipt: ConversationActionReceipt) -> bool:
        # Keep the existing turn open for an authorized work tool. No timer was admitted.
        return (
            receipt.call.name == CRONJOB_MANAGE_ACTION
            and receipt.output.get("status") == "invalid_input"
            and receipt.output.get("action_admitted") is False
            and self.available_for(turn)
        )

    def execute(self, turn: ConversationTurn, call: ConversationActionCall) -> ConversationActionReceipt:
        role, caller_pid = self._resolve_caller(turn)
        if role not in ("gezinshoofd", "gezin", "familie_extern"):
            raise ConversationConflict("Gasten mogen geen timers of triggers beheren")
        args = dict(call.arguments or {})
        action = str(args.get("action") or "").strip().lower()
        now = self._clock()

        if action == "list":
            target_raw = args.get("target_member")
            if role == "gezinshoofd" and target_raw == "*":
                scope_pid: str | None = None
            elif role == "gezinshoofd" and isinstance(target_raw, str) and target_raw.strip():
                scope_pid = self._resolve_target_principal(role, caller_pid, target_raw)
            else:
                scope_pid = caller_pid
            items = self.store.list_triggers(principal_id=scope_pid)
            return ConversationActionReceipt(
                call,
                {"status": "ok", "action": "list", "count": len(items), "triggers": [_serialize_trigger(t, now) for t in items]},
            )

        if action in ("pause", "resume", "remove", "update"):
            tid = str(args.get("trigger_id") or "").strip()
            if not tid:
                raise ConversationConflict("trigger_id is verplicht")
            scope_pid = None if role == "gezinshoofd" else caller_pid
            if action == "remove":
                if not self.store.remove_trigger(tid, principal_id=scope_pid):
                    raise ConversationConflict("Trigger niet gevonden of geen toegang")
                return ConversationActionReceipt(call, {"status": "removed", "trigger_id": tid})
            if action in ("resume", "update"):
                existing = self.store.get_trigger(tid)
                if existing is None or (scope_pid is not None and existing.principal_id != scope_pid):
                    raise ConversationConflict("Trigger niet gevonden of geen toegang")
                if spent_once(existing):
                    raise ConversationConflict("Controleer de laatste aflevering voordat je een nieuwe timer instelt")
                if existing.execution_mode == "agent" and not self._agent_available:
                    raise ConversationConflict(_WORK_GUIDANCE)
                if action == "update":
                    return self._reschedule(call, existing, args, now)
                if existing.trigger_kind == "cron" and existing.cron_expr:
                    try:
                        new_fire = next_cron_fire_utc(existing.cron_expr, existing.timezone_name, now)
                    except ValueError as exc:
                        raise ConversationConflict(str(exc)) from None
                else:
                    new_fire = existing.fire_at
                    if existing.trigger_kind == "one_shot" and new_fire and existing.execution_mode == "deterministic":
                        issue = self._timer_conflict(call, new_fire, now)
                        if issue:
                            return issue
                updated = self.store.set_status(
                    tid, "active", principal_id=scope_pid, now=now, fire_at=new_fire,
                    update_fire_at=(existing.trigger_kind == "cron"), expected=existing,
                )
            else:
                updated = self.store.set_status(tid, "paused", principal_id=scope_pid, now=now)
            if updated is None:
                raise ConversationConflict("Trigger niet gevonden of geen toegang")
            return ConversationActionReceipt(call, {"status": updated.status, "trigger": _serialize_trigger(updated, now)})

        if action == "add":
            kind = str(args.get("trigger_kind") or "one_shot").strip().lower()
            if kind not in VALID_TRIGGER_KINDS:
                raise ConversationConflict(f"Ongeldig trigger_kind: {kind}")
            if role == "familie_extern" and kind not in _REMOTE_FAMILY_ALLOWED_KINDS:
                raise ConversationConflict("Familie op afstand kan alleen tijd-, agenda- of webhook-triggers instellen")
            mode = str(args.get("execution_mode") or "deterministic").strip().lower()
            if mode not in VALID_EXECUTION_MODES:
                raise ConversationConflict(f"Ongeldig execution_mode: {mode}")
            if (mode == "agent" and not self._agent_available) or (mode == "deterministic" and args.get("prompt")):
                return ConversationActionReceipt(call, {
                    "status": "invalid_input", "action_admitted": False, "instruction": _WORK_GUIDANCE,
                })
            name = str(args.get("name") or args.get("message") or "").strip()[:160]
            if not name:
                raise ConversationConflict("Naam of bericht is verplicht voor een nieuwe trigger")
            tz_name = str(args.get("timezone_name") or "").strip() or configured_timezone().key
            try:
                resolve_timezone(tz_name)
            except ValueError as exc:
                raise ConversationConflict(str(exc)) from None

            raw_target = args.get("target_member")
            target_member = raw_target if isinstance(raw_target, str) else None
            target_pid = self._resolve_target_principal(role, caller_pid, target_member)
            if kind == "agentmail":
                if self._agentmail_owner_principal_id is None or target_pid != self._agentmail_owner_principal_id or role != "gezinshoofd":
                    raise ConversationConflict("AgentMail-triggers zijn uitsluitend beschikbaar voor de eigenaar van de inbox")

            cron_expr: str | None = None
            fire_at: datetime | None = None
            if kind == "cron":
                cron_expr = str(args.get("cron_expr") or "").strip()
                if not cron_expr:
                    raise ConversationConflict("cron_expr is verplicht voor trigger_kind='cron'")
                try:
                    parse_cron_expression(cron_expr)
                    fire_at = next_cron_fire_utc(cron_expr, tz_name, now)
                except ValueError as exc:
                    raise ConversationConflict(str(exc)) from None
            elif kind == "one_shot":
                raw_fire = str(args.get("fire_at") or "").strip()
                if not raw_fire:
                    raise ConversationConflict("fire_at is verplicht voor trigger_kind='one_shot'")
                try:
                    fire_at = _parse_iso_utc(raw_fire, tz_name)
                except ValueError as exc:
                    raise ConversationConflict(f"Ongeldig fire_at tijdstip: {exc}") from None

            match_cfg = _validate_match_config(args.get("match_config"))
            if kind == "one_shot" and mode == "deterministic" and fire_at is not None:
                issue = self._timer_conflict(call, fire_at, now)
                if issue:
                    return issue
                if (target_pid == caller_pid and turn.audience.kind == "private_person"
                        and turn.project_id is None and current_initiative() is None
                        and turn.conversation_id.startswith(("dashboard:", "telegram:"))
                        and not turn.conversation_id.startswith("telegram:-")):
                    # Only the host stamps a self-request. Model input cannot set private match fields.
                    match_cfg["_requested_by_recipient"] = caller_pid
            if kind == "arrival" and args.get("target_member") and "person_name" not in match_cfg:
                match_cfg["person_name"] = str(args["target_member"]).strip()
            raw_tok_in = args.get("max_tokens", MAX_AGENT_TOKENS)
            if isinstance(raw_tok_in, bool) or not isinstance(raw_tok_in, int):
                raise ConversationConflict("max_tokens moet een geheel getal zijn")
            action_payload: dict[str, Any] = {
                "message": str(args.get("message") or name).strip()[:800],
                "max_tokens": max(32, min(raw_tok_in, MAX_AGENT_TOKENS)),
            }
            if args.get("prompt"):
                action_payload["prompt"] = str(args["prompt"]).strip()[:800]

            created = self.store.add_trigger(
                principal_id=target_pid, name=name, trigger_kind=kind, execution_mode=mode,
                timezone_name=tz_name, cron_expr=cron_expr, fire_at=fire_at,
                match_config=match_cfg, action_payload=action_payload, now=now,
            )
            return ConversationActionReceipt(call, {"status": "created", "trigger": _serialize_trigger(created, now)})

        raise ConversationConflict(f"Onbekende cronjob_manage actie: {action}")


__all__ = ["CRONJOB_MANAGE_ACTION", "CRONJOB_MANAGE_DESCRIPTOR", "CronjobManageConversation", "cronjob_descriptor"]
