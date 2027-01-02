"""Host-selected read alternatives. Never interpret provider messages as actions."""
from __future__ import annotations

from eva.application.task_runtime import engine


def requires_read_grant(receipt):
    return engine().requires_read_grant(receipt)


def state_read_target(receipt):
    return engine().state_read_target(receipt)


def failed_state_target(receipt):
    return engine().failed_state_target(receipt)


def failed_inventory_target(receipt):
    return engine().failed_inventory_target(receipt)


def alternative_read(receipts, available_actions):
    return engine().alternative_read(receipts, available_actions)


def verification_read(turn, receipts, available):
    return engine().verification_read(turn, receipts, available)


def recheck_alternative(actions, turn, receipts, call) -> None:
    """Check both grants after callbacks and just before dispatching the next step."""
    from eva.application.conversation import ConversationConflict
    available = actions.continuation_action_names(turn)
    if (receipts[-1].call.name not in available
            or (alternative_read(receipts, available) or verification_read(turn, receipts, available)) != call):
        raise ConversationConflict("read alternative is no longer authorized")
