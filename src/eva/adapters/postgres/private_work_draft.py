"""Private, task-bound draft storage. Only committed readback proves a draft."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy.exc import IntegrityError

from eva.adapters.postgres.background_work_progress import _identity, _timeline
from eva.adapters.postgres.initiative_execution import NativeInitiativeGuard
from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict, insert_initial_timeline_thread, transition_timeline_thread,
)
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict,
    ConversationToolDescriptor,
)
from eva.application.initiative_execution import current_initiative
from eva.application.schema_validation import validate_schema_value
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_digital_work import DelegatedInitiativeDigitalWorkSpec

NAME = "save_private_draft"
_EVENT = "PRIVATE_WORK_DRAFT_SAVED"
_LABEL = "Privéconcept · "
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


def _render(call):
    if not isinstance(call, ConversationActionCall) or call.name != NAME:
        raise ConversationConflict("private draft action differs")
    validate_schema_value(call.arguments, _SCHEMA, "private_draft")
    title = call.arguments["title"]
    content = call.arguments["content"]
    if not isinstance(title, str) or not isinstance(content, str):
        raise ConversationConflict("private draft requires text")
    heading = title.removeprefix(_LABEL)
    output = f"# {_LABEL}{heading}\n\n{content}"
    if (not heading.strip() or title.splitlines() != [title] or not content.strip()
            or "\x00" in output or len(output) > 5000):
        raise ConversationConflict("private draft title, content or size differs")
    return output


@dataclass(frozen=True, slots=True)
class _Readback(ConversationActionReceipt):
    # Host-only proof, never accepted from a model/provider status dictionary.
    binding: str = field(kw_only=True, repr=False)


def _binding(call, output):
    return canonical_sha256({"action": call.name, "call_id": call.call_id,
                             "arguments": call.arguments, "receipt": output})


def draft_output(receipt) -> str | None:
    """Recover the exact text only from this adapter's unaltered readback."""
    if type(receipt) is not _Readback:
        return None
    try:
        text = _render(receipt.call)
        if (receipt.output.get("status") == "verified"
                and receipt.output.get("contract") == "EvaPrivateDraftSaved/v1"
                and receipt.output.get("output_sha256") == sha256(text.encode()).hexdigest()
                and receipt.binding == _binding(receipt.call, receipt.output)):
            return text
    except (ConversationConflict, TypeError, ValueError):
        pass
    return None


def _generations(guard, spec):
    """Only ancestors on this admitted chain may occupy earlier physical slots."""
    generations = {spec.work_id: spec.generation}
    if spec.generation > 1:
        events = guard.authority.timeline.events(spec.origin.thread_id)
        # NativeInitiativeGuard checks the entire admission chain before access.
        wanted = (spec.work_id, spec.sha256)
        for event in reversed(events):
            if event.event_type != "PERSONAL_INITIATIVE_WORK_RESUMED":
                continue
            data = event.payload["data"]
            if (data["work_id"], data["spec_sha256"]) == wanted:
                wanted = data["previous_work_id"], data["previous_spec_sha256"]
                generations[wanted[0]] = data["generation"] - 1
        if len(generations) != spec.generation or generations.get(spec.execution_id) != 1:
            raise ConversationConflict("private draft admission chain differs")
    return generations


def _saved(spec, call, step):
    text = _render(call)
    return {"identity": _identity(spec), "work_id": spec.work_id,
            "step_index": step, "call_id": call.call_id, "arguments": dict(call.arguments),
            "output_sha256": sha256(text.encode()).hexdigest()}


class PrivateWorkDraft:
    action_names = (NAME,)
    supports_indexed_steps = True

    def __init__(self, engine, spec, source, authorize, dispatch, clock=None):
        self.engine, self.spec, self.source = engine, spec, source
        self.authorize, self.dispatch = authorize, dispatch
        self.clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0))

    def available_for(self, turn):
        guard = current_initiative()
        if (type(self.spec) is not DelegatedInitiativeDigitalWorkSpec
                or NAME not in self.spec.grant.capability_ids
                or set(self.spec.grant.capability_ids) - {NAME, "save_work_progress"}
                or type(guard) is not NativeInitiativeGuard or guard.work_spec != self.spec
                or guard.resume_work is not None or turn != self.source or turn != guard.turn
                or guard.authority.owner._engine is not self.engine):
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

    def _history(self, guard, step_index):
        spec = self.spec
        if (type(step_index) is not int
                or not 0 <= step_index < (spec.generation + 1) * spec.grant.maximum_tool_calls):
            raise ConversationConflict("private draft step differs")
        events = _timeline(self.engine, spec).events(_thread(spec))
        receipts = {}
        generations = _generations(guard, spec) if events else {}
        call_ids = set()
        previous, generation = -1, 1
        for revision, event in enumerate(events, 1):
            data = event.payload.get("data")
            if (event.event_type != _EVENT or event.sequence != revision
                    or event.thread_id != _thread(spec) or not isinstance(data, dict)
                    or event.payload_sha256 != canonical_sha256(event.payload)):
                raise ConversationConflict("private draft event differs")
            step, work_id = data.get("step_index"), data.get("work_id")
            call_id, arguments = data.get("call_id"), data.get("arguments")
            if (type(step) is not int or not isinstance(work_id, str)
                    or generations.get(work_id, 0) < generation
                    or not previous < step < (generations[work_id] + 1) * spec.grant.maximum_tool_calls
                    or event.checkpoint_id != _thread(spec) + ":" + str(step)
                    or not isinstance(call_id, str) or call_id in call_ids
                    or not isinstance(arguments, dict)):
                raise ConversationConflict("private draft step binding differs")
            call = ConversationActionCall(call_id, NAME, arguments)
            expected = {**_saved(spec, call, step), "work_id": work_id}
            if data != expected:
                raise ConversationConflict("private draft persisted content differs")
            previous, generation = step, generations[work_id]
            call_ids.add(call.call_id)
            output = {"status": "verified", "contract": "EvaPrivateDraftSaved/v1",
                      "revision": revision, "step_index": step, "work_id": work_id,
                      "output_sha256": expected["output_sha256"], "external_state_verified": False}
            receipts[step] = _Readback(call, output, binding=_binding(call, output))
        return receipts

    def pending(self, turn, *, step_index=0):
        return self._history(self._guard(turn), step_index).get(step_index)

    def execute(self, turn, call, *, step_index=0):
        guard = self._guard(turn)
        data = _saved(self.spec, call, step_index)
        history = self._history(guard, step_index)
        if step_index in history:
            replay = history[step_index]
            if replay.call != call:
                raise ConversationConflict("private draft replay differs")
            return replay
        if (step_index <= max(history, default=-1)
                or any(row.call.call_id == call.call_id for row in history.values())):
            raise ConversationConflict("private draft cannot overwrite an existing call")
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
                if history:
                    transition_timeline_thread(conn, timeline._scope_value,
                                               expected_revision=len(history), **values)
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
    history = draft._history(guard, 0)
    return bool(history) and draft_output(history[max(history)]) == output
