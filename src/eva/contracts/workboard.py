"""Field-minimized, read-only wire contract for Eva's durable workboard."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from eva.contracts import base
from eva.contracts.base import ShortText, Timestamp, Version1Contract


class WorkBoardUsage(Version1Contract):
    contract: Literal["EvaWorkBoardUsage/v1"]
    measurement: base.UsageMeasurement
    input_tokens: base.UsageInputTokens = None
    output_tokens: base.UsageOutputTokens = None
    total_tokens: base.UsageTotalTokens = None
    cost_usd_micros: base.UsageCostMicros = None

    @model_validator(mode="after")
    def _unknown_is_never_zero(self) -> WorkBoardUsage:
        base.validate_usage_counters(
            "workboard", self.measurement, self.input_tokens, self.output_tokens,
            self.total_tokens, self.cost_usd_micros,
        )
        return self


class WorkBoardCard(Version1Contract):
    contract: Literal["EvaWorkBoardCard/v1"]
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=240)
    column: Literal["todo", "doing", "attention", "review", "done"]
    worker_name: str = Field(min_length=1, max_length=32)
    worker_role: str = Field(min_length=1, max_length=80)
    worker_health: Literal[
        "waiting", "active", "contact_lost", "finished", "stopped"
    ]
    attempt: int = Field(ge=0, le=3)
    maximum_attempts: int = Field(ge=1, le=3)
    deadline: Timestamp
    duration_seconds: int = Field(ge=0, le=31_536_000)
    overdue: bool
    usage: WorkBoardUsage
    result_status: Literal[
        "not_received",
        "awaiting_review",
        "approved",
        "failed",
        "ambiguous",
        "stopped",
    ]
    reason: ShortText
    changed: Literal[
        "just_now", "minutes_ago", "hours_ago", "days_ago", "unknown"
    ]

    @model_validator(mode="after")
    def _column_and_result_are_honest(self) -> WorkBoardCard:
        allowed = {
            "not_received": {"todo", "doing"},
            "awaiting_review": {"review"},
            "approved": {"done"},
            "failed": {"attention"},
            "ambiguous": {"attention"},
            "stopped": {"done"},
        }
        if self.column not in allowed[self.result_status]:
            raise ValueError("workboard result and column differ")
        if self.attempt > self.maximum_attempts:
            raise ValueError("workboard attempt exceeds its maximum")
        return self


class WorkBoard(Version1Contract):
    contract: Literal["EvaWorkBoard/v1"]
    read_only: Literal[True]
    status: Literal["ready", "unavailable"]
    cards: list[WorkBoardCard] = Field(max_length=64)
    truncated: bool
    message: ShortText

    @model_validator(mode="after")
    def _unavailable_board_has_no_partial_cards(self) -> WorkBoard:
        if self.status == "unavailable" and self.cards:
            raise ValueError("unavailable workboard cannot expose partial cards")
        if self.status == "unavailable" and self.truncated:
            raise ValueError("unavailable workboard cannot claim hidden cards")
        return self


__all__ = ["WorkBoard", "WorkBoardCard", "WorkBoardUsage"]
