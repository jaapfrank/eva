"""One optional, low-urgency thought about an admitted private exchange."""

from datetime import timedelta
import json
import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from eva.adapters.local_tokenizer import native_text
from eva.application.calm_escalation import default_attention_policy
from eva.contracts.timestamps import parse_utc_timestamp
from typing import Any

ORIENTATION_GUIDANCE = (
    " private_orientation_context onderscheidt een werkelijk gekozen vervolgmoment "
    "of nieuwe bronuitkomst van open_orientation. Bij open_orientation is het "
    "verleden een geschiedenis om van te leren, geen opdracht om de laatste "
    "afgeronde vraag opnieuw te beoordelen. Zichtbare afgeronde of geblokkeerde "
    "projecten kiezen geen actueel doel voor jou. Alleen concluderen dat een "
    "afgerond onderzoek geen herhaling nodig heeft, beoordeelt nog niet welke "
    "andere informatie, mogelijkheid of ontwikkeling nu zinvol kan zijn. "
    "Oriënteer je dan breder vanuit jouw rol als huisgenoot en de beschikbare "
    "kennis, of onderzoek een concreet ontbrekend inzicht met de bestaande "
    "toegelaten middelen. Oude proefvoorwaarden en assistentinstellingen zijn "
    "geen volledig beeld van het gezinsleven. De selectie blijft onvolledig; "
    "verzin geen bewonerswens of behoefte. Een onderbouwde pauze blijft geldig, "
    "zonder verplichte taak, bronkeuze of bericht. Bij chosen_attention, "
    "pending_attention of source_followup behoud je juist de oorspronkelijke "
    "bronvraag en voortgang; een nog niet vervallen moment is geen reden voor "
    "tussentijds herhaalonderzoek. "
)


def followup_instructions(name: str, character: str, contact_allowed: bool, *, revisit=False) -> str:
    return native_text().review_followup(name, character, contact_allowed, revisit)


def _clock_context(context):
    try:
        zone = ZoneInfo(os.environ.get("EVA_TIMEZONE") or os.environ.get("TZ") or "Europe/Amsterdam")
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    now = parse_utc_timestamp(context["as_of"])
    local = now.astimezone(zone)
    quiet = default_attention_policy(zone.key).quiet_start
    end = local.replace(hour=quiet.hour, minute=quiet.minute, second=0, microsecond=0)
    if "family_moment" in context:
        deadline = parse_utc_timestamp(context["family_moment"]["review_until"])
    else:
        deadline = parse_utc_timestamp(context["sources"][0]["occurred_at"]) + timedelta(hours=6)
    return local, min(deadline, end.astimezone(now.tzinfo))


def allowed_followup(arguments: dict[str, Any], contact_allowed: bool, *, context=None, revisit=False) -> bool:
    if any(arguments.get(k) is not None for k in ("initiative", "feedback_application")):
        return False
    if (context and context.get("family_moment", {}).get("asked_later") is True
            and not revisit and arguments["disposition"] != "silence"):
        return False
    choice = arguments.get("next_attention")
    if choice is not None:
        if (not contact_allowed or revisit or not context or arguments["disposition"] != "silence"
                or not isinstance(choice, dict) or choice.get("source_event_id") is not None):
            return False
        from eva.application.resident_attention import NextAttention
        try:
            now, until = _clock_context(context)
            if not now < NextAttention.from_payload(choice).at < until:
                return False
        except (ValueError, KeyError, TypeError):
            return False
    if arguments["disposition"] == "silence":
        return arguments["urgency"] == 0 and arguments["expression"] is None
    return (contact_allowed and arguments["urgency"] == 1
            and isinstance(arguments["expression"], str) and len(arguments["expression"]) <= 360)


def prepare_followup(body: dict[str, Any], name: str, character: str, contact_allowed: bool,
                     context: dict | None, *, revisit=False) -> None:
    """Expose just this exchange, never dump unrelated household history."""
    if not context or context.get("available") is not True or len(context.get("sources", ())) != 1:
        raise ValueError("A private follow-up requires exactly one current exchange")
    source = context["sources"][0]
    if not source.get("reply_text"):
        raise ValueError("A private follow-up needs a retained reply")
    local, until = _clock_context(context)
    content = {"as_of": context["as_of"], "local_now": local.isoformat(),
               "review_until": until.strftime("%Y-%m-%dT%H:%M:%SZ"), "private_day_context": {
        "reply_text": source["reply_text"], "reply_truncated": source["reply_truncated"],
        "occurred_at": source["occurred_at"], "text": source["text"], "truncated": source["truncated"],
    }}
    body["input"] = [{"role": "user", "type": "message",
                      "content": json.dumps(content, ensure_ascii=False, separators=(",", ":"))}]
    body["instructions"] = followup_instructions(name, character, contact_allowed, revisit=revisit)



def prepare_family_contact(body, name, character, context, *, revisit=False):
    if (not context or context.get("available") is not True
            or context.get("is_execution_permission") is not False
            or not isinstance(context.get("family_moment"), dict)):
        raise ValueError("A family review requires fresh, private context")
    local = parse_utc_timestamp(context["as_of"]).astimezone(
        ZoneInfo(os.environ.get("EVA_TIMEZONE") or "Europe/Amsterdam"))
    moment = dict(context["family_moment"])
    if not revisit and "review_until" in moment:
        local, until = _clock_context(context)
        moment["review_until"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")
    content = {"local_now": local.isoformat(), "family": moment,
               "recent": [{"at": s["occurred_at"], "text": s["text"], "partial": s["truncated"],
                           "eva": s.get("reply_text"), "eva_partial": s.get("reply_partial")}
                          for s in context["sources"][:3]]}
    body["input"] = [{"role": "user", "type": "message",
                      "content": json.dumps(content, ensure_ascii=False, separators=(",", ":"))}]
    body["instructions"] = native_text().review_family(name, character, moment, revisit)
