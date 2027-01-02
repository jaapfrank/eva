"""Host-selected read alternatives. Never interpret provider messages as actions."""
from __future__ import annotations

from collections.abc import Collection, Sequence

from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.application.task_runtime import engine


def requires_read_grant(receipt: ConversationActionReceipt) -> bool:
    return engine().requires_read_grant(receipt)


def state_read_target(receipt: ConversationActionReceipt) -> str | None:
    return engine().state_read_target(receipt)


def failed_state_target(receipt: ConversationActionReceipt) -> str | None:
    return engine().failed_state_target(receipt)


def failed_inventory_target(receipt: ConversationActionReceipt) -> str | None:
    return engine().failed_inventory_target(receipt)


def alternative_read(receipts: Sequence[ConversationActionReceipt],
                     available_actions: Collection[str]) -> ConversationActionCall | None:
    return engine().alternative_read(receipts, available_actions)


def verification_read(turn, receipts: Sequence[ConversationActionReceipt],
                      available: Collection[str]) -> ConversationActionCall | None:
    return engine().verification_read(turn, receipts, available)


def recheck_alternative(actions, turn, receipts, call) -> None:
    """Check both grants after callbacks and just before dispatching the next step."""
    from eva.application.conversation import ConversationConflict
    available = actions.continuation_action_names(turn)
    if (receipts[-1].call.name not in available
            or (alternative_read(receipts, available) or verification_read(turn, receipts, available)) != call):
        raise ConversationConflict("read alternative is no longer authorized")
