"""Ephemeral proof that an exact turn still belongs to verified private voice."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from eva.application.conversation import ConversationConflict, ConversationTurn


@dataclass(frozen=True)
class _PrivateVoiceEffect:
    source: tuple[str, str, str, str, str, str]
    check: Callable[[], None]


_CURRENT: ContextVar[_PrivateVoiceEffect | None] = ContextVar(
    "eva_private_voice_effect", default=None
)


def _source(turn: ConversationTurn) -> tuple[str, str, str, str, str, str]:
    return (
        turn.tenant_id, turn.installation_id, turn.principal_id,
        turn.conversation_id, turn.message_id, turn.text,
    )


@contextmanager
def private_voice_effect_scope(
    turn: ConversationTurn, check: Callable[[], None],
) -> Iterator[None]:
    """Trusted ingress only. No model input can establish or restore this proof."""
    if turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id:
        raise ConversationConflict("Private voice effect scope requires a private turn")
    token = _CURRENT.set(_PrivateVoiceEffect(_source(turn), check))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def in_private_voice_scope() -> bool:
    """A voice ingress must never be treated as typed dashboard input."""
    return _CURRENT.get() is not None


def require_current_private_voice_effect(turn: ConversationTurn) -> None:
    scope = _CURRENT.get()
    if (scope is None or scope.source != _source(turn)
            or turn.audience.kind != "private_person"
            or turn.audience.principal_id != turn.principal_id):
        raise ConversationConflict("Current verified private voice turn required")
    try:
        scope.check()
    except (ValueError, RuntimeError, OSError) as exc:
        raise ConversationConflict("Private voice authority is no longer current") from exc
