"""Explain a rejected step without exposing prompts or inventing an outcome."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from eva.application.task_runtime import engine

if TYPE_CHECKING:
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt

# The existing delegated worker recognizes this marker to block false completion.
# The foreground response must never include it.
_BACKGROUND_REJECTION = (
    "Die stap is nog niet gestart omdat mijn eigen zoek- of toolopdracht intern niet goed was opgebouwd."
)


def human_rejection(
    call: ConversationActionCall,
    fields: object,
    prompt: str,
    receipts: Sequence[ConversationActionReceipt],
) -> str:
    """Use only the host's structured failure, never raw values from a rejected call."""
    from eva.application.background_execution import has_background_execution

    if has_background_execution():
        return _BACKGROUND_REJECTION
    invalid = {f for f in fields if isinstance(f, str)} if isinstance(fields, (list, tuple)) else set()
    detail = engine().human_rejection(call, invalid, prompt, receipts)
    return _work_status(receipts) + detail


def _work_status(receipts):
    """Preserve proven task reads when the next step cannot start.

    Never recite job text, search previews or a connector's free-form claim.
    A recorded result, confirmed delivery and the current external state are
    distinct facts. Deduplicate by the requested ID, not by the model call.
    """
    found = {}
    for item in receipts:
        if item.call.name != "get_delegated_work":
            continue
        op = item.output.get("operation_result")
        key = item.call.arguments.get("work_id")
        if not isinstance(key, str) or not key:
            continue
        found.pop(key, None)
        if item.output.get("status") != "verified" or not isinstance(op, dict) or op.get("operation") != "get":
            continue
        work = op.get("work")
        if not isinstance(work, dict) or work.get("work_id") != key:
            continue
        result = work.get("result")
        if (work.get("state") not in ("succeeded", "verified") or work.get("result_available") is not True
                or not isinstance(result, dict) or not isinstance(result.get("output"), str)
                or not result["output"].strip()):
            continue
        delivery = work.get("delivery")
        found[key] = isinstance(delivery, dict) and delivery.get("state") == "delivery_acknowledged"
    if not found:
        return ""
    if len(found) == 1:
        return ("Ik vond het eerdere resultaat en de bevestiging van bezorging. " if all(found.values())
                else "Ik vond het opgeslagen resultaat van een eerdere opdracht. ")
    delivery_note = " De bezorging van alle resultaten is bevestigd." if all(found.values()) else ""
    return f"Ik vond de resultaten van {len(found)} eerdere opdrachten.{delivery_note} "
