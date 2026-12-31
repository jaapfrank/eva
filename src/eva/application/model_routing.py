"""Choose effort per request without mutating the shared model or its lease."""
from __future__ import annotations

import re
from copy import copy
from eva.application.direct_contact import current_utterance, routing_text

ASTRA = "gpt-6.3-astra"
_DEEP = re.compile(
    r"\b(?:diepgaand|uitgebreid|grondig|deep|thorough)\w* (?:onderzoek|research|analyse|review|audit|investigation)\b"
    r"|\b(?:oorzaakanalyse|root cause analysis|architectuurreview|systeemanalyse|security audit)\b")
_WORK = re.compile(
    r"\b(?:analyseer|onderzoek|onderbouw|vergelijk|debug|implementeer|refactor|optimaliseer|"
    r"programmeer|ontwerp|ontwikkel|repareer|diagnose|migreer|los op|stappenplan|oorzaak|"
    r"compare|investigate|implement|troubleshoot|analy[sz]e|trade-offs?|migratieplan)\b"
    r"|\b(?:los|zoek)\b.{1,120}\b(?:op|uit waarom)\b"
    r"|\b(?:en daarna|vervolgens|stap voor stap|op basis van|met elkaar vergelijken)\b")
_FAILED = frozenset({"failed", "unavailable", "invalid_input", "read_already_failed",
                     "target_not_found", "ambiguous_target", "effect_unconfirmed", "conflict"})


def request_effort(text, completed=None, prior=()):
    clause = " ".join(current_utterance(routing_text(text)).casefold().split())
    history = (*prior, completed) if completed is not None else prior
    failures = sum(item.output.get("status") in _FAILED for item in history)
    if failures >= 2 or _DEEP.search(clause):
        return "max"
    if failures or _WORK.search(clause) or len(clause.split()) >= 80:
        return "high"
    return "low"


def contact_sufficient(model, turn, completed, prior):
    baseline = getattr(model, "baseline", model)
    return (getattr(baseline, "_model", None) != ASTRA or
            request_effort(turn.text, completed, prior) == "low")


def for_request(model, turn, completed, prior):
    """The chosen work profile is a floor. A repair can raise it for this step."""
    if model._model != ASTRA:
        return model
    effort = request_effort(turn.text, completed, prior)
    if effort == "low" or model._reasoning_effort in ("max", effort) or (
            effort == "high" and model._reasoning_effort == "xhigh"):
        return model
    scoped = copy(model)
    scoped._reasoning_effort = effort
    return scoped


def contact_eligible(model, actions, turn, completed, prior, receipts):
    """The actual routing reference, shared by ordinary and advised turns."""
    if model is None or not contact_sufficient(model, turn, completed, prior):
        return False
    from eva.application.conversation import MEMORY_SEARCH_ACTION
    from eva.application.voice_context import STOP_VOICE_WORK, VERIFY_VOICE, SPEAK_AND_CONTINUE

    contact_receipts = {
        MEMORY_SEARCH_ACTION, STOP_VOICE_WORK, VERIFY_VOICE, SPEAK_AND_CONTINUE,
        "read_recent_activity",
        "search_public_info",
        "manage_holostage",
        "list_reusable_procedures", "resolve_reusable_procedure",
        "start_delegated_work", "start_background_research", "start_digital_work", "list_delegated_work", "get_delegated_work", "get_related_work", "search_delegated_work", "revise_digital_work",
        "stop_delegated_work", "stop_related_work", "resume_delegated_work",
        "set_household_work_destination",
        "list_own_initiatives", "get_own_initiative_result",
        "stop_own_initiative", "give_initiative_feedback",
        "schedule_digital_work", "schedule_work_resume", "list_scheduled_work", "cancel_scheduled_work", "cancel_work_chain",
    }
    provider_contact_reply = getattr(actions, "contact_reply_allowed", None)
    def contact_receipt(receipt):
        # Contact stays eligible only while the entire history is ordinary contact or reads.
        return receipt.call.name in contact_receipts or (
            receipt.call.name == "use_connector_tool"
            and isinstance(receipt.call.arguments.get("tool_id"), str)
            and receipt.call.arguments["tool_id"].startswith("eva-stored-result:")
            and receipt.output.get("source") == "stored_connector_result"
            and receipt.output.get("external_state_verified") is False
            and receipt.output.get("status") in {"verified", "selection_invalid"}) or (
            callable(provider_contact_reply)
            and provider_contact_reply(turn, receipt) is True)

    return ((completed is None or contact_receipt(completed))
            and all(contact_receipt(item) for item in receipts))
