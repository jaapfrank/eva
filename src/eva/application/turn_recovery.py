"""One host-selected alternative within the current turn and its existing grants."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationTurn,
)
from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256


def accepted_work(receipt: ConversationActionReceipt) -> str | None:
    """Only reuse the admitting model's message if the host released it."""
    message = receipt.output.get("acceptance_message")
    if (receipt.call.name in {"start_delegated_work", "start_background_research", "start_digital_work"}
            and receipt.output.get("status") == "verified"
            and isinstance(message, str) and message.strip() and len(message) <= 240
            and "independent_slot" not in receipt.output):
        return message
    return None


def recovered_admission(
    turn: ConversationTurn, receipts: list[ConversationActionReceipt], actions: object,
    maximum_words: int, checkpoint: Callable[[], None],
) -> str | None:
    """Recover one private admission after interruption before reply commit."""
    from eva.application.cancellation import check_cancellation
    from eva.application.conversation import ConversationConflict, _bounded_reply_text
    from eva.application.guest_conversation import guest_turn

    if (len(receipts) != 1 or turn.project_id is not None or turn.observation_binding is not None
            or turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
            or guest_turn(turn) or turn.conversation_id.startswith(("household:", "telegram:-"))):
        return None
    receipt = receipts[0]
    message = accepted_work(receipt)
    result = receipt.output.get("operation_result")
    work = result.get("work") if isinstance(result, dict) else None
    if (not message or receipt.call.arguments.get("acceptance_message") != message
            or not isinstance(work, dict) or not work.get("work_id")
            or work.get("state") not in {"admitted", "call_started"} or work.get("stop_requested") is not False):
        return None
    checkpoint()
    check_cancellation()
    factory = getattr(actions, "reply_guard", None)
    guard = factory(turn, tuple(receipts)) if callable(factory) else None
    if not callable(guard):
        return None
    # Reopen the exact receipt and recheck owner, current state and stop flag.
    text = guard(_bounded_reply_text(message, maximum_words))
    checkpoint()
    check_cancellation()
    if not isinstance(text, str) or not text.strip():
        raise ConversationConflict("invalid recovered acceptance")
    return text


def _schedule_call(turn: ConversationTurn, receipt: ConversationActionReceipt,
                   prompt: str, at: str) -> ConversationActionCall | None:
    """Resolve the authorized job's civil time and preserve its stable receipt identity."""
    args = receipt.call.arguments
    try:
        fire = datetime.fromisoformat(at)
        requested = datetime.fromisoformat(turn.occurred_at)
        if args.get("timezone_name"):
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                zone = ZoneInfo(str(args["timezone_name"]))
            except ZoneInfoNotFoundError:
                return None
            if fire.tzinfo is None or fire.astimezone(zone).utcoffset() != fire.utcoffset():
                return None
        if (fire.tzinfo is None or fire.microsecond or not requested < fire <= requested + timedelta(days=30)):
            return None
        run_at = fire.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError, OverflowError):
        return None
    schedule: dict[str, JsonValue] = {"task": prompt, "run_at": run_at}
    call_id = "eva_schedule_" + canonical_sha256([receipt.call.call_id, schedule])[:32]
    return ConversationActionCall(call_id, "schedule_digital_work", {"schedule": schedule})


def work_schedule(turn: ConversationTurn, receipt: ConversationActionReceipt,
                  available: tuple[str, ...]) -> ConversationActionCall | None:
    return engine().work_schedule(turn, receipt, available)


def timer_question(receipt: ConversationActionReceipt, available: tuple[str, ...]) -> str:
    return engine().timer_question(receipt, available)
