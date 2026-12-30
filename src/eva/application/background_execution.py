"""Host-bound execution identity without changing an authorized source turn."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from eva.application.task_runtime import engine
from typing import Iterator
from collections.abc import Callable

from eva.application.conversation import ConversationConflict, ConversationTurn


@dataclass(frozen=True, slots=True)
class BackgroundExecutionScope:
    source_turn: ConversationTurn
    work_id: str
    authorize_dispatch: Callable[[ConversationTurn], None] | None = None
    remaining_model_output_tokens: Callable[[ConversationTurn], int] | None = None
    remaining_model_time_seconds: Callable[[ConversationTurn], float] | None = None
    validate_source: Callable[[ConversationTurn], None] | None = None
    independent_task: str | None = None

    _namespace: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_namespace", engine().delegation_scope(self))

    @property
    def namespace(self) -> str:
        return self._namespace


_current: ContextVar[BackgroundExecutionScope | None] = ContextVar(
    "eva_background_execution", default=None,
)


@contextmanager
def background_execution(scope: BackgroundExecutionScope) -> Iterator[None]:
    """Bind one admitted work item; nesting must not replace its identity."""
    if not isinstance(scope, BackgroundExecutionScope):
        raise TypeError("background execution scope is required")
    if _current.get() is not None:
        raise ConversationConflict("background execution cannot be nested")
    token = _current.set(scope)
    try:
        yield
    finally:
        _current.reset(token)


def independent_task(turn: ConversationTurn) -> str | None:
    scope = _current.get()
    return scope.independent_task if scope is not None and turn == scope.source_turn else None


def background_execution_namespace(turn: ConversationTurn) -> str | None:
    """Return a job namespace only for the exact host-bound source turn."""
    scope = _current.get()
    if scope is None:
        return None
    return engine().delegation_namespace(scope, turn)


def authorize_background_dispatch(turn: ConversationTurn) -> None:
    """Recheck the durable job immediately before a connector effect starts."""
    scope = _current.get()
    if scope is not None:
        engine().delegation_dispatch(scope, turn)


def background_model_output_limit(turn: ConversationTurn) -> int | None:
    """Read the admitted task's remaining output allowance for its exact source."""
    scope = _current.get()
    if scope is None:
        return None
    return engine().delegation_allowance(scope, turn, False)


def background_model_time_limit(turn: ConversationTurn) -> float | None:
    """Use the admitted job's remaining time, without renewing its deadline."""
    scope = _current.get()
    if scope is None:
        return None
    return engine().delegation_allowance(scope, turn, True)


def has_background_execution() -> bool:
    """Whether the host has bound the current execution to a durable task."""
    return _current.get() is not None


def retained_background_source(source: dict) -> ConversationTurn | None:
    """Return only this task's host-validated source, never an arbitrary old message."""
    scope = _current.get()
    return None if scope is None else engine().delegation_source(scope, source)
