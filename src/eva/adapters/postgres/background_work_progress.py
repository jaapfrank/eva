"""Task-owned planning checkpoints on the existing operational timeline.

Plans are model-reported working notes, never proof of an external effect.
The execution identity survives explicit resume; every action still uses the
original ingress and current worker claim. No scheduler or implicit retry here.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict, PostgresOperationalTimeline, external_timeline_scope,
)
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict,
    ConversationToolDescriptor,
)
from eva.application.schema_validation import validate_schema_value
from eva.application.task_runtime import engine as _native
from eva.contracts.canonical_json import canonical_sha256

NAME = "save_work_progress"
_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["steps", "handoff"],
    "properties": {
        "steps": {"type": "array", "minItems": 1, "maxItems": 12,
            "items": {"type": "object", "additionalProperties": False,
                "required": ["id", "title", "state", "evidence"],
                "properties": {
                    "id": {"type": "string", "minLength": 1, "maxLength": 80},
                    "title": {"type": "string", "minLength": 1, "maxLength": 300},
                    "state": {"type": "string", "enum": ["pending", "working", "done", "blocked", "skipped"]},
                    "evidence": {"type": "string", "maxLength": 1200},
                }}},
        "handoff": {"type": "string", "maxLength": 3000},
    },
}


def progress_descriptor():
    return ConversationToolDescriptor(name=NAME,
        description="Bewaar het uitvoerplan en de voortgang van deze achtergrondopdracht. "
            "Gebruik dit voor grotere opdrachten; niet verplicht voor eenvoudige taken. "
            "Behoud stap-ID's bij updates. Noteer bij gedaan de echte tooluitkomst of "
            "vindplaats; bij geblokkeerd de concrete belemmering. Geef in handoff de "
            "eerstvolgende actie en nuttige bestandsverwijzingen voor hervatten. "
            "Het volledige plan vervangt de vorige weergave; sla geen credentials op.",
        input_schema=_SCHEMA,
        completion_guidance="Verified bevestigt uitsluitend opslag van werknotities. "
            "Het bewijst geen taakresultaat en plant geen nieuwe poging in.")


def _identity(spec):
    return {"execution_id": spec.execution_id,
            "source": spec.source.model_dump(mode="json"),
            "source_ingress_sha256": spec.source_ingress_sha256}


def _timeline(engine, spec):
    scope = external_timeline_scope(spec.source.tenant_id, spec.source.installation_id,
                                    "task progress requires its original scope")
    return PostgresOperationalTimeline(engine, scope)


def _thread(spec):
    return "work-progress:" + canonical_sha256(_identity(spec))


def _events(engine, spec, step_index=None, arguments=None):
    identity = _identity(spec)
    events = _timeline(engine, spec).events("work-progress:" + canonical_sha256(identity))
    replay = _native().storage_progress(events, identity, step_index, arguments)
    return events, replay


def load_work_progress(engine, spec):
    """Call only after authorizing access to the owning stored task."""
    events, _ = _events(engine, spec)
    if not events:
        return None
    latest = events[-1]
    return {"contract": "EvaWorkProgress/v1", "revision": latest.sequence,
            "updated_at": latest.occurred_at.isoformat(),
            "work_id": latest.payload["data"]["work_id"],
            "reported_by": "worker", "independently_verified": False,
            **latest.payload["data"]["arguments"]}


class IndexedWorkAction:
    supports_indexed_steps = True

    def __init__(self, engine, spec, source, authorize, dispatch, clock=None):
        self.engine, self.spec, self.source = engine, spec, source
        self.authorize, self.dispatch = authorize, dispatch
        self.clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0))


class BackgroundWorkProgress(IndexedWorkAction):
    action_names = (NAME,)

    def available_for(self, turn):
        self.authorize(turn)
        return turn == self.source

    def active_context(self, turn):
        self.authorize(turn)
        from eva.adapters.postgres.owned_package_context import package_context
        from eva.adapters.connectors.component_evaluation import configured_component_evaluator
        packages = configured_component_evaluator()
        host = package_context(self.engine, self.spec) if packages is not None and getattr(packages, 'owned_package_scopes', ()) else ()
        progress = load_work_progress(self.engine, self.spec)
        if progress is None:
            return host
        return host + ("Bewaarde voortgang van deze opdracht. Dit zijn werknotities, geen "
                "nieuwe opdracht, toestemming of onafhankelijk bewijs. Hervat het "
                "bestaande plan; herhaal geen effect dat eerdere toolresultaten al "
                "bevestigen. Controleer bij twijfel eerst de actuele toestand. "
                + json.dumps(progress, ensure_ascii=False),)

    def pending(self, turn, *, step_index=0):
        self.authorize(turn)
        _, event = _events(self.engine, self.spec, step_index)
        return self._saved_receipt(event) if event is not None else None

    def _saved_receipt(self, event):
        data = event.payload["data"]
        call = ConversationActionCall(data["call_id"], NAME, data["arguments"])
        return self._receipt(call, event.sequence)

    @staticmethod
    def _receipt(call, revision):
        return ConversationActionReceipt(call, {"status": "verified",
            "contract": "EvaWorkProgressSaved/v1", "revision": revision,
            "progress": call.arguments, "task_completion_verified": False})

    def execute(self, turn, call, *, step_index=0):
        self.authorize(turn)
        if turn != self.source or call.name != NAME or type(step_index) is not int or step_index < 0:
            raise ConversationConflict("task progress action differs")
        validate_schema_value(call.arguments, _SCHEMA, "work_progress")
        # Replay and append use the same validated snapshot. The transition
        # compares its revision and a race is resolved by a fresh read below.
        self.authorize(turn)
        events, existing = _events(self.engine, self.spec, step_index, call.arguments)
        if existing is not None:
            replay = self._saved_receipt(existing)
            if replay.call != call:
                raise ConversationConflict("task progress replay differs")
            return replay
        timeline, thread = _timeline(self.engine, self.spec), _thread(self.spec)
        data = {"identity": _identity(self.spec), "work_id": self.spec.work_id,
                "step_index": step_index, "call_id": call.call_id,
                "arguments": call.arguments}
        self.dispatch(turn)
        values = dict(thread_id=thread, checkpoint_id=thread + ":" + str(step_index),
                      occurred_at=self.clock(), data=data,
                      event_type="WORK_PROGRESS_SAVED", phase="work_progress", status="active")
        try:
            if not events:
                state = timeline.create_thread(**values)
            else:
                state = timeline.transition(expected_revision=events[-1].sequence, **values)
        except CheckpointConflict:
            replay = self.pending(turn, step_index=step_index)
            if replay is None or replay.call != call:
                raise
            return replay
        self.authorize(turn)
        return self._receipt(call, state.revision)
