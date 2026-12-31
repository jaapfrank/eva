"""Host-selected read alternatives. Never interpret provider messages as actions."""
from __future__ import annotations

from collections.abc import Collection, Sequence

from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.application.task_runtime import engine


def requires_read_grant(receipt: ConversationActionReceipt) -> bool:
    return engine().read_requires_grant(receipt)


def state_read_target(receipt: ConversationActionReceipt) -> str | None:
    return engine().read_state_target(receipt)


def failed_state_target(receipt: ConversationActionReceipt) -> str | None:
    return engine().read_failed_target(receipt, "home_assistant_request")


def failed_inventory_target(receipt: ConversationActionReceipt) -> str | None:
    return engine().read_failed_target(receipt, "read_home_assistant_inventory")


def alternative_read(receipts: Sequence[ConversationActionReceipt],
                     available_actions: Collection[str]) -> ConversationActionCall | None:
    return engine().read_alternative(receipts, available_actions)


def verification_read(turn, receipts: Sequence[ConversationActionReceipt],
                      available: Collection[str]) -> ConversationActionCall | None:
    return engine().read_verification(turn, receipts, available)


def recheck_alternative(actions, turn, receipts, call) -> None:
    engine().read_recheck(actions, turn, receipts, call)
