"""A stop sent in reply to a message is scoped to that request."""
from eva.application.conversation import GroundedReply
from eva.application.telegram_ingress import STOP_COMMANDS


def _stop_referenced_work(runtime, turn, foreground):
    service = getattr(runtime, "_delegated_work_owner_service", None)
    if service is None or not service.available_for(turn):
        return foreground
    rows = service.replied_work(turn)
    if len(rows) != 1:
        return foreground if not rows else None
    work = rows[0]
    if work.state not in {"admitted", "call_started"}:
        return foreground or f"‘{work.title}’ draait niet meer."
    result = service.execute("stop", turn, work_id=work.spec.work_id, request_key=service.command_key(turn))
    stopped = result.get("work") or {}
    if stopped.get("state") == "stopped":
        return f"Ik heb ‘{work.title}’ gestopt."
    if stopped.get("stop_requested"):
        return f"Ik heb gevraagd om ‘{work.title}’ te stoppen. Een begonnen stap kan nog afronden."
    return f"Ik heb geen bevestiging dat ‘{work.title}’ is gestopt."


def stop_command(runtime, journal, turn):
    if turn.text.strip().casefold() not in STOP_COMMANDS:
        return None
    quoted = turn.reply_context
    count = journal.request_conversation_stop(
        principal_id=turn.principal_id, conversation_id=turn.conversation_id,
        request_message_id=turn.message_id,
        **({"target_message_id": quoted.source_ref} if quoted else {}),
    )
    text = None
    if count:
        text = ("Ik start geen verdere stappen voor de lopende opdracht. "
                "Een stap die al in behandeling is, kan nog afronden.")
    if quoted:
        # A foreground stop can race with admission. Even a confirmed stop of
        # that turn does not prove its already admitted background work stopped.
        text = _stop_referenced_work(runtime, turn, text) or (
            "Welke opdracht bedoel je? Ik kan dit bericht niet aan één taak koppelen.")
    if text is None:
        # Unquoted requests can still address previously admitted background work.
        return None
    return journal.commit_reply(turn, GroundedReply(
        conversation_id=turn.conversation_id, message_id=turn.message_id, text=text,
        evidence_memory_ids=(), generated_at=turn.occurred_at, provider="runtime:conversation-stop-command",
    ))
