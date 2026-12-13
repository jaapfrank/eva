"""Choose effort per request without mutating the shared model or its lease."""
from __future__ import annotations

import re
from copy import copy
from eva.application.direct_contact import current_utterance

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
    clause = " ".join(current_utterance(text).casefold().split())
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
