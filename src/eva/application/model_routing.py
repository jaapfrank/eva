"""Choose effort per request without mutating the shared model or its lease."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from typing import Any

from eva.application.task_runtime import engine

ASTRA = "gpt-6.3-astra"
_EFFORT: ContextVar[tuple[Any, str, Any, tuple[Any, ...], str] | None] = ContextVar("eva_request_effort", default=None)


def request_effort(text, completed=None, prior=()):
    return engine().request_effort(text, completed, prior)


def contact_effort(model, turn, completed, prior):
    baseline = getattr(model, "baseline", model)
    if getattr(baseline, "_model", None) == ASTRA:
        return request_effort(turn.text, completed, prior)
    return None


def contact_sufficient(model, turn, completed, prior, effort=None):
    if effort is None:
        effort = contact_effort(model, turn, completed, prior)
    return effort in (None, "low")


@contextmanager
def scoped_effort(turn, completed, prior, effort):
    """Reuse only the current decision, including across provider decorators."""
    scope = (turn, turn.text, completed, tuple(prior), effort) if effort is not None else None
    token = _EFFORT.set(scope)
    try:
        yield
    finally:
        _EFFORT.reset(token)


def for_request(model, turn, completed, prior, effort=None):
    """The chosen work profile is a floor. A repair can raise it for this step."""
    if model._model != ASTRA:
        return model
    scope = _EFFORT.get()
    if (effort is None and scope is not None and turn is scope[0] and turn.text == scope[1]
            and completed is scope[2] and isinstance(prior, (list, tuple))
            and len(prior) == len(scope[3]) and all(a is b for a, b in zip(prior, scope[3]))):
        effort = scope[4]
    if effort is None:
        effort = request_effort(turn.text, completed, prior)
    if effort == "low" or model._reasoning_effort in ("max", effort) or (
            effort == "high" and model._reasoning_effort == "xhigh"):
        return model
    scoped = copy(model)
    scoped._reasoning_effort = effort
    return scoped


def contact_eligible(model, actions, turn, completed, prior, receipts, effort=None):
    """The actual routing reference, shared by ordinary and advised turns."""
    if model is None or not contact_sufficient(model, turn, completed, prior, effort):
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
