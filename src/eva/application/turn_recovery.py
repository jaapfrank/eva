"""One host-selected alternative within the current turn and its existing grants."""

from datetime import UTC, datetime, timedelta

from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationTurn,
)
from eva.application.read_alternative import alternative_read, verification_read
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256


def rejected_timer(receipt: ConversationActionReceipt) -> bool:
    return (receipt.call.name == "cronjob_manage"
            and receipt.output.get("status") == "invalid_input"
            and receipt.output.get("action_admitted") is False)


def work_schedule(turn: ConversationTurn, receipt: ConversationActionReceipt,
                  available: tuple[str, ...]) -> ConversationActionCall | None:
    """Translate only a complete private one-shot job, never a reminder or a recurrence."""
    args = receipt.call.arguments
    prompt = args.get("prompt")
    at = args.get("fire_at")
    allowed = {"action", "name", "execution_mode", "prompt", "fire_at", "trigger_kind",
               "target_member", "cron_expr", "match_config", "message", "trigger_id", "max_tokens", "timezone_name"}
    if (not rejected_timer(receipt) or "schedule_digital_work" not in available
            or turn.audience.kind != "private_person" or turn.project_id is not None
            or not args.keys() <= allowed or args.get("action") != "add" or args.get("execution_mode") != "agent"
            or args.get("trigger_kind", "one_shot") != "one_shot"
            or any(args.get(k) for k in ("target_member", "cron_expr", "match_config", "message",
                                           "trigger_id", "max_tokens"))
            or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 800
            or not isinstance(at, str)):
        return None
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


def next_action(turn, completed, receipts, available):
    if completed is None:
        return None
    if rejected_timer(completed):
        return work_schedule(turn, completed, available)
    if not receipts or completed is not receipts[-1]:
        return None
    return alternative_read(receipts, available) or verification_read(turn, receipts, available)


def timer_question(receipt: ConversationActionReceipt, available: tuple[str, ...]) -> str:
    answer = receipt.output.get("answer")
    if (rejected_timer(receipt) and receipt.output.get("time_conflict") in ("past", "quiet")
            and isinstance(answer, str) and 0 < len(answer) <= 180):
        return answer
    args = receipt.call.arguments
    if args.get("target_member"):
        return "De werkplanning hoort bij je eigen account. Voor wie is de opdracht bedoeld?"
    if args.get("trigger_kind", "one_shot") != "one_shot" or args.get("cron_expr"):
        if "schedule_digital_work" in available:
            return "Wanneer moet ik de eerste keer beginnen en met welk vast interval moet ik dit herhalen?"
        return "Voor deze herhaling is geen digitale opdracht ingepland."
    if "schedule_digital_work" not in available:
        return "Werk plannen is voor dit gesprek niet beschikbaar. Ik heb geen vervangende herinnering ingesteld."
    if not args.get("prompt") or args.get("execution_mode") != "agent" or args.get("message"):
        return "Wil je op dat moment een herinnering krijgen of moet ik dan iets uitvoeren?"
    if args.get("max_tokens") or args.get("match_config") or args.get("trigger_id"):
        return "Die extra voorwaarden passen niet in de werkplanning. Ik heb ze niet stilzwijgend weggelaten."
    return "Welke datum en tijd in de komende dertig dagen bedoel je precies?"
