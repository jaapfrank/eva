"""Reconstruct feedback from current private sources, without a second profile."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from eva.application.task_runtime import engine


@dataclass(frozen=True, slots=True)
class PreferenceExchange:
    message_id: str
    channel: str
    text: str | None
    reply: str | None
    at: datetime
    replied_at: datetime | None
    principal_id: str


def reuse_allowed(*, private: bool, same_person: bool, same_goal: bool, sources_current: bool,
                  temporary: bool, withdrawn: bool, rejected: bool, accepted_count: int) -> bool:
    """Eligibility for a provisional context hint only. See EvaPolicy.reuseAllowed."""
    return engine().reuse_allowed(private, same_person, same_goal, sources_current,
                                  temporary, withdrawn, rejected, accepted_count)


@dataclass(frozen=True, slots=True)
class PrivateSources:
    """An ephemeral snapshot. Only the original sources enter semantic recall."""
    documents: tuple[dict[str, Any], ...]
    exchanges: tuple[PreferenceExchange, ...]


@dataclass(frozen=True, slots=True)
class Adjustment:
    assumption: str
    direction: str
    temporary: bool


@dataclass(frozen=True, slots=True)
class Feedback:
    """A source-linked inference. Acknowledging a reply never verifies an action."""
    goal: tuple[str, ...]
    adjustment: Adjustment
    outcome: str
    evidence: tuple[str, ...]


def adjustment(text: str) -> Adjustment | None:
    return engine().adjustment(text)


def withdrawn(text):
    return engine().withdrawn(text)


def local_only(text):
    return engine().local_only(text)


def feedback_history(rows: tuple[PreferenceExchange, ...]) -> tuple[Feedback, ...]:
    return engine().feedback_history(rows)


def eligible_query(query):
    return engine().eligible_query(query)


def possible_reuse(texts, query_text: str | None) -> bool:
    return engine().possible_reuse(texts, query_text)


def preference_hint(query, rows, principals):
    return engine().preference_hint(query, rows, principals)


def current_cue(turn, recent) -> tuple[str, ...]:
    return engine().current_cue(turn, recent)


def local_preference(text, kind):
    return engine().local_preference(text, kind)


def unavailable_preference(text, record):
    return engine().unavailable_preference(text, record)


def without_local_adjustments(sources):
    return engine().without_local_adjustments(sources)
