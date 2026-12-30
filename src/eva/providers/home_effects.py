"""Verify a requested effect using a second read path, never a repeated write."""

from urllib.error import HTTPError as HTTPError

from eva.application.cancellation import WorkInterrupted as WorkInterrupted, check_cancellation as check_cancellation
from eva.application.conversation import ConversationActionReceipt, ConversationConflict as ConversationConflict
from eva.application.task_runtime import engine


def _matches(before, after, service, body):
    return engine().ha_change_matches(before, after, service, body)


def verify_changes(provider, call, targets, commands, summary, field, **extra):
    """Use fresh evidence for every selected entity. Preserve uncertainty across the reply guard."""
    return engine().ha_verify_changes(provider, call, targets, commands, summary, field, extra)


def unconfirmed(call, operation, total):
    return ConversationActionReceipt(call, {
        "status": "effect_unconfirmed", "operation": operation, "targets": total,
        "external_state_verified": False,
        "guidance": "Het resultaat is na controle niet bevestigd. Herhaal de wijziging niet.",
    })
