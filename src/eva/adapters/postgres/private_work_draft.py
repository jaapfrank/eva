"""Private, task-bound draft storage. Only committed readback proves a draft."""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.exc import IntegrityError

from eva.adapters.postgres.background_work_progress import IndexedWorkAction, _identity, _timeline
from eva.application.task_runtime import engine as _native
from eva.adapters.postgres.initiative_execution import NativeInitiativeGuard
from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict, insert_initial_timeline_thread, transition_timeline_thread,
)
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionReceipt, ConversationConflict,
    ConversationToolDescriptor,
)
from eva.application.initiative_execution import current_initiative
from eva.contracts.canonical_json import canonical_sha256

NAME = "save_private_draft"
_EVENT = "PRIVATE_WORK_DRAFT_SAVED"
_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "content"],
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 160},
        "content": {"type": "string", "minLength": 1, "maxLength": 5000},
    },
}


def draft_descriptor():
    return ConversationToolDescriptor(name=NAME, input_schema=_SCHEMA,
        description="Bewaar een volledig privéconcept bij deze eigen opdracht. Geef een korte "
            "titel op één regel en de concrete inhoud. Samen met de automatische kop "
            "‘# Privéconcept · ’ en twee regeleinden maximaal 5000 tekens. Bewaar geen "
            "geheimen. Dit publiceert of verstuurt niets.",
        completion_guidance="Verified bevestigt alleen dat het privéconcept lokaal is "
            "opgeslagen en teruggelezen. Claim geen externe actie of verificatie.")


def _thread(spec):
    return "private-work-draft:" + canonical_sha256(_identity(spec))


@dataclass(frozen=True, slots=True)
class _Readback(ConversationActionReceipt):
    # Host-only proof, never accepted from a model/provider status dictionary.
    binding: str = field(kw_only=True, repr=False)


def draft_output(receipt) -> str | None:
    """Recover the exact text only from this adapter's unaltered readback."""
    try:
        return _native().delegation_draft_output(receipt)
    except (ConversationConflict, TypeError, ValueError):
        return None


class PrivateWorkDraft(IndexedWorkAction):
    action_names = (NAME,)

    def available_for(self, turn):
        guard = current_initiative()
        if guard is None or not _native().delegation_draft_admitted(
            self.spec, guard, turn, self.source, self.engine
        ):
            return False
        self.authorize(turn)
        return (guard._repair_incident_id is None and guard.maintenance_origin is None
                and guard.owned_package_origin is None)

    def _guard(self, turn):
        guard = current_initiative()
        if type(guard) is not NativeInitiativeGuard or not self.available_for(turn):
            raise ConversationConflict("private draft requires the original admitted native task")
        return guard

    def active_context(self, turn):
        self._guard(turn)
        return ()

    def _history(self, guard, step_index, *, latest=False, call=None):
        spec = self.spec
        thread = _thread(spec)
        events = _timeline(self.engine, spec).events(thread)
        ancestors = guard.authority.timeline.events(spec.origin.thread_id) if events and spec.generation > 1 else ()
        return _native().storage_draft_history(events, thread, spec, ancestors, step_index, latest, call)

    def pending(self, turn, *, step_index=0):
        return self._history(self._guard(turn), step_index)[0]

    def execute(self, turn, call, *, step_index=0):
        guard = self._guard(turn)
        if not isinstance(call, ConversationActionCall):
            raise ConversationConflict("private draft action differs")
        replay, revision, data = self._history(guard, step_index, call=call)
        if replay is not None:
            return replay
        timeline, thread = _timeline(self.engine, self.spec), _thread(self.spec)
        self.dispatch(turn)
        values = dict(thread_id=thread, checkpoint_id=thread + ":" + str(step_index),
                      occurred_at=self.clock(), data=data,
                      event_type=_EVENT, phase="private_draft", status="active")
        try:
            with self.engine.begin() as conn:
                # The same owner/initiative rows serialize stop and this append.
                guard.check_locked(conn)
                timeline._scope(conn)
                if revision:
                    transition_timeline_thread(conn, timeline._scope_value,
                                               expected_revision=revision, **values)
                else:
                    insert_initial_timeline_thread(conn, timeline._scope_value, **values)
        except (CheckpointConflict, IntegrityError):
            # A competing writer can only win with the exact same bound call.
            pass
        receipt = self.pending(turn, step_index=step_index)
        if receipt is None or receipt.call != call or receipt.output["work_id"] != self.spec.work_id:
            raise ConversationConflict("private draft committed readback differs")
        return receipt


def matches_saved_draft(guard, spec, output):
    """The caller holds the initiative lock through commit. Recheck the latest persisted version."""
    if type(guard) is not NativeInitiativeGuard or guard.work_spec != spec:
        return False
    draft = PrivateWorkDraft(guard.authority.owner._engine, spec, guard.turn, guard.check, None)
    latest = draft._history(guard, 0, latest=True)[0]
    return latest is not None and draft_output(latest) == output
