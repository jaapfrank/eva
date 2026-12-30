"""Host-bound context for native work; model text never grants authority."""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

from eva.application.task_runtime import engine as task_engine
from eva.application.conversation import ConversationConflict, ConversationTurn


class InitiativeGuard(Protocol):
    def check(self, turn: ConversationTurn) -> None: ...
    def action_allowed(self, name: str) -> bool: ...
    def authorize_request(self, request, *, phase: str) -> None: ...
    def instructions(self) -> str: ...


_current: ContextVar[InitiativeGuard | None] = ContextVar("eva_native_initiative", default=None)


def current_initiative() -> InitiativeGuard | None:
    return _current.get()


def require_initiative_context(turn: ConversationTurn) -> InitiativeGuard | None:
    return task_engine().mandate_context(turn, _current.get())


@contextmanager
def initiative_execution(guard: InitiativeGuard):
    token = _current.set(guard)
    try:
        yield
    finally:
        _current.reset(token)


def authorize_initiative_action(turn: ConversationTurn, name: str) -> None:
    guard = require_initiative_context(turn)
    if guard is not None and not guard.action_allowed(name):
        raise ConversationConflict("initiative action has no admitted cost and authority profile")


@dataclass(frozen=True, slots=True)
class NativeInitiativeDelegation:
    """Host queue receipt, never a completed native reply."""
    work_id: str


def unstarted_profile_refresh(work) -> bool:
    """Host evidence for a retired admission that never crossed a call boundary.

    This is not a retry policy for failed, uncertain, stopped or leased work.
    The immutable queue row remains the source of the zero-dispatch evidence.
    """
    return task_engine().mandate_unstarted(work)


# Independently audited historical producer: the first selected tool failed in
# OwnerResearchContinuationTool.prepare before tool admission or dispatch.
# This is a finite repair certificate, not a retry policy for uncertain work.
_PREPARATION_FAILURE_PRODUCERS = {
    ("3af2711588f5613ec52aa15232ae8335f93b8fa08af6f4ce94609d1009f2abad",
     "4e9ad0325ee0840cfe16d2212b3a465413f44870d52aba11cac46b68f2874cea"):
        "native-research-public-projection-before-first-dispatch-v1",
    ("f478f99bc3c99816bf41cd64a09a50e5553ce9a82aee1f80cc17e83891d21f93",
     "02e70758637b3ceefec093f5fede3d74a5e42d5081a68ab2fb228e5de1e774a9"):
        "owner-research-native-prepare-before-first-dispatch-v1",
}


_CERTIFIED_PREPARATION_EVIDENCE_SHA256 = frozenset({
    "c23436b8afb3077371bfa73aba97c58da689e3ee6936ca2b77a10e7c934a4219",
    "aac8aeca4077805e37b30afd9fc64fcf541fa551c0ddea0770d92db9335062ad",
})


def certified_preparation_evidence(work):
    """Proof of no task-tool dispatch; actual model/DB usage is NOT zero."""
    return task_engine().mandate_preparation(work)


def valid_preparation_evidence(value, *, work_id, spec_sha256):
    """Validate the immutable certificate already checked against a locked row."""
    return task_engine().mandate_certificate(value, work_id, spec_sha256)
