"""Request-local host measurements, published only with the owning private reply."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from hashlib import sha256
import json
from logging import Logger
from typing import TYPE_CHECKING, Iterator, TypedDict

from eva.contracts.base import JsonValue

if TYPE_CHECKING:
    from eva.application.conversation import ConversationActionReceipt, ConversationTurn


class _Timings(TypedDict):
    completions: list[JsonValue]
    fractions: dict[str, JsonValue]
    durable_ms: dict[str, JsonValue]


_ACTIVE: ContextVar[tuple[ConversationTurn, _Timings] | None] = ContextVar("action_timings", default=None)


@contextmanager
def capture(turn: ConversationTurn) -> Iterator[None]:
    private = (turn.audience.kind == "private_person" and turn.audience.principal_id == turn.principal_id
               and not turn.project_id and not turn.observation_binding and turn.principal_id != "guest-room-visitor"
               and turn.conversation_id.startswith(("dashboard:", "telegram:", "voice:"))
               and not turn.conversation_id.startswith("telegram:-")
               and (not turn.conversation_id.startswith("voice:room:")
                    or turn.conversation_id == f"voice:room:{turn.principal_id}"))
    token = _ACTIVE.set((turn, _Timings(completions=[], fractions={}, durable_ms={})) if private else None)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def model_time(turn: ConversationTurn, request_id: str, sequence: int) -> datetime:
    """The timeline stores whole seconds. Preserve ties in the same execution only."""
    now = datetime.now(UTC)
    active = _ACTIVE.get()
    if active and active[0] is turn and len(active[1]["fractions"]) < 512:
        active[1]["fractions"][f"{request_id}:{sequence}"] = now.microsecond
    return now.replace(microsecond=0)


def reply_metadata(turn: ConversationTurn) -> dict[str, JsonValue]:
    active = _ACTIVE.get()
    if not active or active[0] is not turn:
        return {}
    # The canonical reply timestamp can equal ingress even after seconds of
    # work. Keep completion separate without changing journal replay identity.
    values = active[1]
    result: dict[str, JsonValue] = {"completed_at": datetime.now(UTC).isoformat(),
        "completions": values["completions"], "fractions": values["fractions"], "durable_ms": values["durable_ms"]}
    return {"action_timing": result}


def _status(receipt: ConversationActionReceipt) -> str:
    from eva.application.outcome_learning import negative_fields, receipt_failures

    data = receipt.output
    status = data.get("status")
    if data.get("verification_conflict") is True:
        return "conflict"
    if data.get("action_admitted") is False:
        return "rejected"
    if status in ("conflict", "timed_out", "failed", "rejected") and isinstance(status, str):
        return status
    if negative_fields(data) or receipt_failures(receipt) or status in ("unavailable", "authentication_failed", "target_not_found"):
        return "failed"
    if (status == "verified" and data.get("external_state_verified") is not False
            and data.get("completeness") in (None, "complete")):
        return "proof_recorded"
    return "needs_help"


def completed(logger: Logger, turn: ConversationTurn, receipt: ConversationActionReceipt,
              index: int, elapsed_ms: int, *, phase_index: int | None = None) -> None:
    at = datetime.now(UTC).isoformat()
    logger.info("conversation_action_completion %s", json.dumps({
        "message_id_sha256": sha256(turn.message_id.encode()).hexdigest(),
        "action": receipt.call.name, "status": receipt.output.get("status", "unknown"),
        **({"phase_index": phase_index} if phase_index is not None else {"interpretation_reused": True}),
        "elapsed_ms": elapsed_ms, "received_at": at,
    }, separators=(",", ":")))
    active = _ACTIVE.get()
    if not active or active[0] is not turn or not 1 <= index <= 256:
        return
    if receipt.output.get("durable") is True:
        # Only the existing checkpoint can supply the outcome of a durable step.
        key = f"{index}:" + sha256(receipt.call.name.encode()).hexdigest()
        if len(active[1]["durable_ms"]) < 256:
            active[1]["durable_ms"][key] = elapsed_ms
    elif len(active[1]["completions"]) < 256:
        active[1]["completions"].append({"index": index, "status": _status(receipt), "at": at,
            "elapsed_ms": elapsed_ms, "action_sha256": sha256(receipt.call.name.encode()).hexdigest()})
