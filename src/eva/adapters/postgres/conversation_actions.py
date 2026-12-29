"""Durable model-chosen conversation actions backed by the operational timeline."""

from __future__ import annotations

from eva.application.task_runtime import engine as _actions

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
import hashlib
import time

import sqlalchemy as sa

# Native action_jobs::fanout resolves this factory on the adapter module.
from eva.adapters.postgres.delivery import PostgresFanoutDeliveryStore as PostgresFanoutDeliveryStore
from eva.adapters.postgres.durable_goals import PostgresDurableGoalStore
from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    CheckpointState,
    CheckpointStatus,
    PostgresOperationalTimeline,
    TimelineEvent,
    TimelineScope,
)
from eva.application.conversation import (
    ConversationModelUsage,
    ConversationActionCall,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationExternalToolPort,
    ConversationTurn,
)
from eva.application.delivery import FanoutDeliverySinkPort
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_json_bytes
from eva.application.personal_interests import (
    CompletedPersonalExploration,
    PersonalInterestClaim,
    PersonalInterestExploration,
)
from eva.application.research import (
    CurrentResearchPort,
    ResearchArtifact,
)
from eva.application.file_batches import (
    TextBatchPort,
)
from eva.application.validated_edits import (
    ValidatedTextEditPort,
)
from eva.application.repository_improvements import (
    RepositoryImprovementModelPort,
    RepositoryImprovementPort,
)


_TOOL_SCOPE: ContextVar[frozenset[str] | None] = ContextVar("conversation_tool_scope", default=None)


@contextmanager
def isolated_conversation_tools(*names: str):
    """Narrow this turn to registered providers, without granting any new permissions."""
    parent = _TOOL_SCOPE.get()
    token = _TOOL_SCOPE.set(frozenset(names) if parent is None else parent.intersection(names))
    try:
        yield
    finally:
        _TOOL_SCOPE.reset(token)


_ACTION = "adopt_personal_interest"
_FANOUT_DELIVERY_ACTION = "deliver_test_message_fanout"
_DURABLE_GOAL_ACTION = "create_bounded_durable_goal"
_DURABLE_GOAL_CANCEL_ACTION = "cancel_active_durable_goal"
_CURRENT_RESEARCH_ACTION = "research_current_options"
_DOCUMENT_TASK_ACTION = "checkpoint_document_task"
_FILE_BATCH_ACTION = "convert_text_batch_to_markdown"
_VALIDATED_FILE_EDIT_ACTION = "edit_text_file_with_focused_validation"
_OBSERVATION_IDENTITY_CORRECTION_ACTION = "record_observation_identity_correction"
_FILE_BATCH_TERMINAL_EVENTS = {
    "FILE_BATCH_COMPLETED",
    "FILE_BATCH_FAILED",
    "FILE_BATCH_PARTIALLY_COMPLETED",
}
_FILE_BATCH_MAX_ATTEMPTS = 3
_FILE_BATCH_RETRY_SECONDS = 1.0
_VALIDATED_FILE_EDIT_TERMINAL_EVENTS = {
    "VALIDATED_FILE_EDIT_COMMITTED",
    "VALIDATED_FILE_EDIT_ROLLED_BACK",
}
_REPOSITORY_IMPROVEMENT_ACTION = "improve_isolated_repository"
_REPOSITORY_IMPROVEMENT_TERMINAL_EVENTS = {
    "REPOSITORY_IMPROVEMENT_COMMITTED",
    "REPOSITORY_IMPROVEMENT_ROLLED_BACK",
}


_TURN_ID_FIELDS = {
    "document": ("conversation_id", "principal_id", "project_id"),
    "document_task": (
        "conversation_id",
        "message_id",
        "principal_id",
        "project_id",
    ),
    "message": ("message_id",),
    "person": ("message_id", "principal_id"),
    "project": ("message_id", "principal_id", "project_id"),
}


def _turn_id(
    turn: ConversationTurn, kind: str, prefix: str, scope: str = "message"
) -> str:
    identity: dict[str, JsonValue] = {
        "installation_id": turn.installation_id,
        "kind": kind,
        "tenant_id": turn.tenant_id,
        **{field: getattr(turn, field) for field in _TURN_ID_FIELDS[scope]},
    }
    from eva.application.background_execution import background_execution_namespace
    namespace = background_execution_namespace(turn)
    if namespace is not None:
        identity["execution_namespace"] = namespace
    return prefix + hashlib.sha256(canonical_json_bytes(identity)).hexdigest()[:32]


class PostgresConversationActions:
    """Persist Eva's chosen interest before the final conversational claim."""

    def __init__(
        self,
        engine: sa.Engine,
        research: CurrentResearchPort | None = None,
        file_batch: TextBatchPort | None = None,
        validated_file_edit: ValidatedTextEditPort | None = None,
        repository_improvement: RepositoryImprovementPort | None = None,
        repository_improvement_model: RepositoryImprovementModelPort | None = None,
        fanout_delivery: FanoutDeliverySinkPort | None = None,
        durable_goal_provider: str | None = None,
        durable_goal_recipients: tuple[str, ...] = (),
        external_tools: tuple[ConversationExternalToolPort, ...] = (),
        native_research: ConversationExternalToolPort | None = None,
        initiative_adopter=None,
        *,
        owner_research: ConversationExternalToolPort | None = None,
    ) -> None:
        self._engine = engine
        self._initiative_adopter = initiative_adopter
        self._external_tools = tuple(external_tools)
        self._native_research = native_research
        self._external_tool_by_action: dict[str, ConversationExternalToolPort] = {}
        for provider in self._external_tools:
            for name in provider.action_names:
                if not name or len(name) > 120 or name in self._external_tool_by_action:
                    raise ValueError("external conversation tool names are invalid or duplicated")
                self._external_tool_by_action[name] = provider
        self._research = research
        self._owner_research_steps = owner_research
        self._file_batch = file_batch
        self._validated_file_edit = validated_file_edit
        if (repository_improvement is None) != (repository_improvement_model is None):
            raise ValueError("repository improvement configuration is incomplete")
        self._repository_improvement = repository_improvement
        self._repository_improvement_model = repository_improvement_model
        self._fanout_delivery = fanout_delivery
        if durable_goal_provider is not None and (
            not durable_goal_provider.strip() or not durable_goal_recipients
        ):
            raise ValueError("durable goal provider configuration is incomplete")
        if len(set(durable_goal_recipients)) != len(durable_goal_recipients) or any(
            not item.strip() or len(item) > 160 for item in durable_goal_recipients
        ):
            raise ValueError("durable goal delivery recipients are invalid")
        self._durable_goal_provider = durable_goal_provider
        self._durable_goal_recipients = durable_goal_recipients

    def _durable_goal_store(self, turn: ConversationTurn) -> PostgresDurableGoalStore:
        return PostgresDurableGoalStore(
            self._engine,
            tenant_id=turn.tenant_id,
            installation_id=turn.installation_id,
        )

    @property
    def action_names(self) -> tuple[str, ...]:
        return _actions().action_names(self)

    def available_action_names(self, turn: ConversationTurn) -> tuple[str, ...]:
        return _actions().action_available(self, turn)

    def _step_tools(self, turn: ConversationTurn):
        return _actions().action_providers(self, turn)

    _tool_scope = _TOOL_SCOPE
    requires_bound_read = True

    def can_continue_after(self, turn, receipt):
        """Only the registered receipt owner can admit its native continuation."""
        provider = self._external_tool_by_action.get(receipt.call.name)
        eligible = None if provider is None else getattr(provider, "can_continue_after", None)
        return callable(eligible) and eligible(turn, receipt) is True

    def contact_reply_allowed(self, turn, receipt):
        """Let only the registered provider classify its completed confirmation."""
        provider = self._external_tool_by_action.get(receipt.call.name)
        eligible = getattr(provider, "contact_reply_allowed", None)
        return callable(eligible) and eligible(turn, receipt) is True

    def conversation_instructions(self, turn, available_names):
        values = []
        providers = (self._external_tools if turn.audience.kind == "private_person" and _TOOL_SCOPE.get() is None
                     else self._step_tools(turn))
        for provider in providers:
            guidance = getattr(provider, "conversation_instructions", None)
            if callable(guidance):
                values.extend(guidance(turn, available_names))
        return tuple(dict.fromkeys(values))

    def continuation_action_names(self, turn: ConversationTurn) -> tuple[str, ...]:
        return _actions().action_continuations(self, turn)

    def pending_step(
        self, turn: ConversationTurn, *, step_index: int
    ) -> ConversationActionReceipt | None:
        return _actions().action_step(self, turn, step_index, None, True)

    def execute_step(
        self, turn: ConversationTurn, call: ConversationActionCall, *, step_index: int
    ) -> ConversationActionReceipt:
        return _actions().action_step(self, turn, step_index, call, False)

    def silent_completion_allowed(self, turn, receipts):
        if len(receipts) != 1:
            return False
        provider = self._external_tool_by_action.get(receipts[0].call.name)
        eligible = getattr(provider, "silent_completion_allowed", None)
        return callable(eligible) and eligible(turn, receipts) is True

    def reuse_verified_action(self, turn):
        return _actions().action_reuse(self, turn)

    def select_explicit_command(self, turn, available):
        return _actions().action_explicit(self, turn, available)

    def explicit_command_result(self, turn, receipt):
        provider = self._external_tool_by_action.get(receipt.call.name)
        reader = getattr(provider, "explicit_command_result", None)
        return reader(turn, receipt) if callable(reader) else None

    def discovered_read_result(self, turn, receipts):
        provider = self._external_tool_by_action.get(receipts[-1].call.name)
        reader = getattr(provider, "discovered_read_result", None)
        return reader(turn, receipts) if callable(reader) else None

    def direct_voice_reply(self, turn, receipts):
        if len(receipts) != 1:
            return None
        provider = self._external_tool_by_action.get(receipts[0].call.name)
        reader = getattr(provider, "direct_voice_reply", None)
        return reader(turn, receipts) if callable(reader) else None

    def reply_guard(self, turn, receipts):
        """Delegate final consistency checks only to tools used by this turn."""
        guards = []
        visited = set()
        for receipt in receipts:
            provider = self._external_tool_by_action.get(receipt.call.name)
            factory = getattr(provider, "reply_guard", None)
            if not callable(factory) or id(provider) in visited:
                continue
            visited.add(id(provider))
            guard = factory(turn, receipts)
            if guard is not None:
                guards.append(guard)
        if not guards:
            return None

        def reconcile(text):
            for guard in guards:
                text = guard(text)
            return text
        return reconcile

    def memory_query_hints(self, turn: ConversationTurn) -> tuple[str, ...]:
        binding = turn.observation_binding
        if binding is None:
            return ()
        timeline = self._timeline(turn)
        states = timeline.list_checkpoints(
            thread_prefix="memory:observation-identity:",
            phases=("identity_correction_recorded",),
            statuses=("completed",),
            updated_before=self._timestamp(turn),
            limit=128,
        )
        for state in states:
            events = timeline.events(state.thread_id)
            if len(events) != 1 or events[0].event_type != (
                "OBSERVATION_IDENTITY_CORRECTED"
            ):
                continue
            data = self._event_data(events[0])
            if (
                data.get("binding_sha256") != binding.binding_sha256
                or data.get("principal_id") != turn.principal_id
                or data.get("project_id") != turn.project_id
            ):
                continue
            corrected_name = data.get("corrected_name")
            if not isinstance(corrected_name, str) or not corrected_name:
                raise ConversationConflict(
                    "observation identity retrieval hint is malformed"
                )
            return (corrected_name,)
        return ()

    def pending(self, turn: ConversationTurn) -> ConversationActionReceipt | None:
        return _actions().action_pending(self, turn)

    def active_context(self, turn: ConversationTurn) -> tuple[str, ...]:
        from eva.adapters.postgres.conversation_grounding import recent_tool_context
        from eva.application.initiative_execution import require_initiative_context
        from eva.application.provider_context import collect_provider_context

        if turn.audience.kind == "telegram_group" or _TOOL_SCOPE.get() is not None:
            return ()
        if turn.audience.kind == "household":
            return (*collect_provider_context(self._step_tools(turn), turn),
                    *recent_tool_context(self, turn))
        if require_initiative_context(turn) is not None:
            # The durable native claim is already supplied by guard.instructions().
            # Never relabel completed/stopped owner work as an active new goal.
            return ()
        timeline = self._timeline(turn)
        document_events = timeline.events(self._document_episode_thread_id(turn))
        current_document = self._current_document_task(document_events)
        states = timeline.list_checkpoints(
            thread_prefix="intent:personal-interest:",
            statuses=("active", "waiting_for_proof", "completed", "failed"),
            updated_before=self._timestamp(turn),
            limit=8,
        )
        context: list[str] = []
        if current_document is not None:
            content = str(current_document["content"])
            if len(content) > 8_000:
                content = content[:8_000] + "\n[checkpointcontext begrensd]"
            context.append(
                "Direct actieve documenttaak in dit gesprek: "
                f"‘{current_document['title']}’, bestand {current_document['filename']}, "
                f"laatst geverifieerde SHA-256 {current_document['content_sha256']}. "
                "Ga bij een deiktisch vervolg uitsluitend hiermee door, niet met een "
                f"ouder project. Laatste volledige checkpoint:\n{content}"
            )
        if states:
            context.extend(_actions().action_interests(self, turn, timeline, states, 2 - len(context)))
        context.extend(collect_provider_context(self._external_tools, turn))
        context.extend(recent_tool_context(self, turn))
        if self._durable_goal_provider is not None:
            goals = self._durable_goal_store(turn).waiting(
                observed_before=self._timestamp(turn), limit=32
            )
            owned = [goal for goal in goals if goal.owner_id == turn.principal_id]
            for goal in owned[-3:]:
                context.append(
                    "Actieve, duurzame gebruikersafspraak die ook na dit gesprek blijft "
                    f"lopen: {goal.description}. Zij wacht uiterlijk tot "
                    f"{goal.wake.deadline.isoformat().replace('+00:00', 'Z')} op "
                    f"{goal.wake.provider}:{goal.wake.resource}, namelijk "
                    f"{goal.wake.field}={goal.wake.expected_value}. Beantwoord een losse "
                    "tussenvraag normaal, maar doe niet alsof deze afspraak daardoor is "
                    "afgerond of geannuleerd."
                )
        return tuple(context)

    def latest_research(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        principal_id: str,
    ) -> ResearchArtifact | None:
        """Reopen the newest completed research artifact in the exact scope."""

        if not tenant_id or not installation_id or not principal_id:
            raise ValueError("current research scope is incomplete")
        timeline = self._timeline_for(tenant_id, installation_id)
        states = timeline.list_checkpoints(
            thread_prefix="research:current-research:",
            phases=("research_completed",),
            statuses=("completed",),
            limit=32,
        )
        for state in states:
            events = timeline.events(state.thread_id)
            if not events:
                continue
            admission = self._event_data(events[0])
            if admission.get("principal_id") != principal_id:
                continue
            completed = next(
                (
                    event
                    for event in reversed(events)
                    if event.event_type == "CURRENT_RESEARCH_COMPLETED"
                ),
                None,
            )
            if completed is not None:
                return self._research_artifact_from_event(completed)
        return None

    def execute(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        return _actions().action_execute(self, turn, call)

    def _execute_personal_interest(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        arguments = self._validated_arguments(call.arguments)
        timeline = self._timeline(turn)
        legacy = timeline.events(self._intent_thread_id(turn))
        if legacy:
            receipt = self._receipt_from_event(turn, legacy[0], disposition="already_adopted")
            self._link_to_conversation(turn, receipt)
            return receipt
        intent_id = (self._native_intent_id(turn) if self._initiative_adopter is not None
                     else self._intent_id(turn))
        thread_id = "intent:" + intent_id
        data: dict[str, JsonValue] = {
            "action_call_id": call.call_id,
            "action_name": call.name,
            "conversation_id": turn.conversation_id,
            "intent_id": intent_id,
            "kind": "personal_interest",
            "motivation": arguments["motivation"],
            "next_exploration": arguments["next_exploration"],
            "principal_id": turn.principal_id,
            "source_message_id": turn.message_id,
            "title": arguments["title"],
        }
        if self._initiative_adopter is not None:
            result = self._initiative_adopter(turn, data, now=self._timestamp(turn))
            if result["status"] not in {"adopted", "already_adopted"}:
                raise ConversationConflict("initiative not admitted: " + result["reason"])
            if result["intent_id"] != intent_id or result["thread_id"] != thread_id:
                raise ConversationConflict("initiative adoption identity differs")
            event = timeline.events(thread_id)[0]
            receipt = self._receipt_from_event(turn, event, disposition=result["status"])
            self._link_to_conversation(turn, receipt)
            return receipt
        try:
            timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"{thread_id}:adopted",
                occurred_at=self._timestamp(turn),
                data=data,
                event_type="PERSONAL_INTENT_ADOPTED",
                phase="intent_adopted",
                status="active",
                operation_id=intent_id,
            )
            disposition = "adopted"
            event = timeline.events(thread_id)[0]
        except CheckpointConflict:
            events = timeline.events(thread_id)
            if not events:
                raise ConversationConflict(
                    "personal intent collision has no durable event"
                ) from None
            event = events[0]
            disposition = "already_adopted"
        receipt = self._receipt_from_event(turn, event, disposition=disposition)
        self._link_to_conversation(turn, receipt)
        return receipt

    def _execute_observation_identity_correction(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        binding = turn.observation_binding
        if binding is None:
            raise ConversationConflict(
                "identity correction requires a bound photo observation"
            )
        arguments = self._validated_observation_identity_correction_arguments(
            call.arguments
        )
        thread_id = self._observation_identity_correction_thread_id(turn)
        correction_id = (
            "observation-identity:"
            + hashlib.sha256(
                (
                    f"{turn.tenant_id}\0{turn.installation_id}\0{turn.principal_id}\0"
                    f"{binding.binding_sha256}\0{turn.message_id}"
                ).encode()
            ).hexdigest()
        )
        data: dict[str, JsonValue] = {
            "action_call_id": call.call_id,
            "action_name": call.name,
            "binding_sha256": binding.binding_sha256,
            "conversation_id": turn.conversation_id,
            "corrected_name": arguments["corrected_name"],
            "correction_id": correction_id,
            "kind": "observation_identity_correction",
            "media_sha256": binding.media_sha256,
            "media_type": binding.media_type,
            "observation_id": binding.observation_id,
            "principal_id": turn.principal_id,
            "project_id": turn.project_id,
            "source_message_id": turn.message_id,
            "source_ref": binding.source_ref,
            "subject_region_sha256": binding.subject_region_sha256,
        }
        timeline = self._timeline(turn)
        events = self._admit_action(timeline, turn, thread_id, data, checkpoint="recorded",
            event_type="OBSERVATION_IDENTITY_CORRECTED", phase="identity_correction_recorded",
            operation_id=correction_id, status="completed", conflict="observation identity correction replay differs")
        return self._observation_identity_correction_receipt(turn, events)

    def _admit_action(self, timeline: PostgresOperationalTimeline, turn: ConversationTurn,
                      thread_id: str, data: dict[str, JsonValue], *, checkpoint: str, event_type: str,
                      phase: str, operation_id: str, conflict: str,
                      status: CheckpointStatus = "active") -> tuple[TimelineEvent, ...]:
        """Resume a competing admission only when its complete durable payload matches."""
        try:
            timeline.create_thread(
                thread_id=thread_id, checkpoint_id=f"{thread_id}:{checkpoint}",
                occurred_at=self._timestamp(turn), data=data, event_type=event_type,
                phase=phase, status=status, operation_id=operation_id,
            )
        except CheckpointConflict:
            events = timeline.events(thread_id)
            if not events or events[0].event_type != event_type or self._event_data(events[0]) != data:
                raise ConversationConflict(conflict) from None
            return events
        return timeline.events(thread_id)

    def _observation_identity_correction_receipt(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> ConversationActionReceipt:
        return _actions().conversation_receipt("correction", turn, events)

    def _execute_validated_file_edit(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        if self._validated_file_edit is None:
            raise ConversationConflict("validated file edit is unavailable")
        arguments = self._validated_file_edit_arguments(call.arguments)
        try:
            plan = self._validated_file_edit.prepare(
                target_path=str(arguments["target_path"]),
                old_text=str(arguments["old_text"]),
                new_text=str(arguments["new_text"]),
                test_manifest_path=str(arguments["test_manifest_path"]),
            )
        except ValueError as error:
            raise ConversationConflict(str(error)) from error
        timeline = self._timeline(turn)
        thread_id = self._validated_file_edit_thread_id(turn)
        data: dict[str, JsonValue] = {
            "action_call_id": call.call_id,
            "action_name": call.name,
            "arguments": arguments,
            **_actions().conversation_record("edit_plan", plan, False),
            "conversation_id": turn.conversation_id,
            "principal_id": turn.principal_id,
            "project_id": turn.project_id,
            "source_message_id": turn.message_id,
        }
        events = self._admit_action(timeline, turn, thread_id, data, checkpoint="prepared",
            event_type="VALIDATED_FILE_EDIT_PREPARED", phase="validated_file_edit_prepared",
            operation_id=self._validated_file_edit_operation_id(turn), conflict="validated file edit replay differs")
        if len(events) == 1:
            self._resume_validated_file_edit(turn, events)
            events = timeline.events(thread_id)
        return self._validated_file_edit_receipt(turn, events)

    def _execute_repository_improvement(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        if (
            self._repository_improvement is None
            or self._repository_improvement_model is None
        ):
            raise ConversationConflict("repository improvement is unavailable")
        project_directory = _actions().conversation_arguments("repository", call.arguments)["project_directory"]
        try:
            snapshot = self._repository_improvement.inspect(
                project_directory=project_directory,
                captured_at=self._timestamp(turn),
            )
        except ValueError as error:
            raise ConversationConflict(str(error)) from error
        if not snapshot.failed_checks:
            raise ConversationConflict("repository has no evidenced improvement")
        thread_id = self._repository_improvement_thread_id(turn)
        data: dict[str, JsonValue] = {
            "action_call_id": call.call_id,
            "action_name": call.name,
            "conversation_id": turn.conversation_id,
            "principal_id": turn.principal_id,
            "project_id": turn.project_id,
            "snapshot": _actions().conversation_record("snapshot", snapshot, False),
            "source_message_id": turn.message_id,
        }
        timeline = self._timeline(turn)
        events = self._admit_action(timeline, turn, thread_id, data, checkpoint="snapshot",
            event_type="REPOSITORY_SNAPSHOT_RECORDED", phase="repository_snapshot_recorded",
            operation_id=self._repository_improvement_operation_id(turn), conflict="repository improvement replay differs")
        if events[-1].event_type not in _REPOSITORY_IMPROVEMENT_TERMINAL_EVENTS:
            self._resume_repository_improvement(turn, events)
            events = timeline.events(thread_id)
        return self._repository_improvement_receipt(turn, events)

    def _resume_repository_improvement(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> None:
        if (
            self._repository_improvement is None
            or self._repository_improvement_model is None
            or not events
            or events[0].event_type != "REPOSITORY_SNAPSHOT_RECORDED"
        ):
            raise ConversationConflict("repository improvement cannot resume")
        snapshot = _actions().conversation_plan("repository", turn, events[0])
        timeline = self._timeline(turn)
        thread_id = self._repository_improvement_thread_id(turn)
        if len(events) == 1:
            proposal = self._repository_improvement_model.choose_repository_improvement(
                snapshot
            )
            selected = _actions().conversation_choice(snapshot, proposal, None, turn)
            state = timeline.load(thread_id)
            timeline.transition(
                thread_id=thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"{thread_id}:patch-prepared",
                operation_id=self._repository_improvement_operation_id(turn),
                phase="repository_patch_prepared",
                status="active",
                event_type="REPOSITORY_IMPROVEMENT_PATCH_PREPARED",
                occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
                data={
                    "problem_evidence_sha256": selected.evidence_sha256,
                    "proposal": _actions().conversation_record("proposal", proposal, False),
                    "repository_sha256": snapshot.repository_sha256,
                    "source_message_id": turn.message_id,
                },
            )
            events = timeline.events(thread_id)
        if len(events) == 2:
            if events[1].event_type != "REPOSITORY_IMPROVEMENT_PATCH_PREPARED":
                raise ConversationConflict("repository improvement events differ")
            prepared = self._event_data(events[1])
            proposal = _actions().conversation_record("proposal", prepared.get("proposal"), True)
            _actions().conversation_choice(snapshot, proposal, prepared, turn)
            try:
                result = self._repository_improvement.apply(snapshot, proposal)
            except (RuntimeError, ValueError) as error:
                raise ConversationConflict(str(error)) from error
            state = timeline.load(thread_id)
            timeline.transition(
                thread_id=thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"{thread_id}:{result.status}",
                operation_id=self._repository_improvement_operation_id(turn),
                phase=f"repository_improvement_{result.status}",
                status="completed",
                event_type=(
                    "REPOSITORY_IMPROVEMENT_COMMITTED"
                    if result.status == "committed"
                    else "REPOSITORY_IMPROVEMENT_ROLLED_BACK"
                ),
                occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
                data={
                    "problem": proposal.problem,
                    "problem_evidence": proposal.evidence,
                    "result": _actions().conversation_record("result", result, False),
                    "source_message_id": turn.message_id,
                },
            )

    def _repository_improvement_receipt(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> ConversationActionReceipt:
        return _actions().conversation_receipt("repository", turn, events)

    def _resume_validated_file_edit(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> None:
        if self._validated_file_edit is None or not events:
            raise ConversationConflict("validated file edit cannot resume")
        plan = _actions().conversation_plan("edit", turn, events[0])
        try:
            result = self._validated_file_edit.execute(plan)
        except (RuntimeError, ValueError) as error:
            raise ConversationConflict(str(error)) from error
        state = self._timeline(turn).load(self._validated_file_edit_thread_id(turn))
        self._timeline(turn).transition(
            thread_id=self._validated_file_edit_thread_id(turn),
            expected_revision=state.revision,
            checkpoint_id=f"{self._validated_file_edit_thread_id(turn)}:{result.status}",
            operation_id=self._validated_file_edit_operation_id(turn),
            phase=f"validated_file_edit_{result.status}",
            status="completed",
            event_type=(
                "VALIDATED_FILE_EDIT_COMMITTED"
                if result.status == "committed"
                else "VALIDATED_FILE_EDIT_ROLLED_BACK"
            ),
            occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
            data={**_actions().conversation_record("edit_result", result, False), "source_message_id": turn.message_id},
        )

    @staticmethod
    def _validated_file_edit_arguments(
        raw: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return _actions().conversation_arguments("edit", raw)

    def _validated_file_edit_receipt(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> ConversationActionReceipt:
        return _actions().conversation_receipt("edit", turn, events)

    def _execute_file_batch(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        if self._file_batch is None:
            raise ConversationConflict("bestandsbatch is niet beschikbaar")
        arguments = self._validated_file_batch_arguments(call.arguments)
        plan = self._file_batch.prepare(
            source_directory=str(arguments["source_directory"]),
            destination_directory=str(arguments["destination_directory"]),
        )
        timeline = self._timeline(turn)
        thread_id = self._file_batch_thread_id(turn)
        data: dict[str, JsonValue] = {
            "action_call_id": call.call_id,
            "action_name": call.name,
            "conversation_id": turn.conversation_id,
            **_actions().conversation_record("batch", plan, False),
            "principal_id": turn.principal_id,
            "project_id": turn.project_id,
            "source_message_id": turn.message_id,
        }
        events = self._admit_action(timeline, turn, thread_id, data, checkpoint="admitted",
            event_type="FILE_BATCH_ADMITTED", phase="file_batch_admitted",
            operation_id=self._file_batch_operation_id(turn), conflict="bestandsbatchreplay verschilt")
        if len(events) == 1:
            self._resume_file_batch(turn, events)
            events = timeline.events(thread_id)
        return self._file_batch_receipt(turn, events)

    def _resume_file_batch(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> None:
        if self._file_batch is None or not events:
            raise ConversationConflict("bestandsbatch kan niet hervatten")
        native = _actions()
        plan = native.conversation_plan("batch", turn, events[0])
        timeline = self._timeline(turn)
        thread_id = self._file_batch_thread_id(turn)
        attempt_events = [
            event
            for event in events
            if event.event_type == "FILE_BATCH_ATTEMPT_RECORDED"
        ]
        last_attempt_data = (
            None if not attempt_events else self._event_data(attempt_events[-1])
        )
        while len(attempt_events) < _FILE_BATCH_MAX_ATTEMPTS:
            if last_attempt_data is not None:
                if not native.conversation_batch("retry", last_attempt_data):
                    break
                time.sleep(_FILE_BATCH_RETRY_SECONDS)
            result = native.conversation_batch("attempt", self._file_batch.execute(plan))
            state = timeline.load(thread_id)
            attempt = len(attempt_events) + 1
            timeline.transition(
                thread_id=thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"{thread_id}:attempt:{attempt}",
                operation_id=self._file_batch_operation_id(turn),
                phase="file_batch_attempted",
                status="active",
                event_type="FILE_BATCH_ATTEMPT_RECORDED",
                occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
                data={**result, "attempt": attempt, "source_message_id": turn.message_id},
            )
            attempt_events.append(timeline.events(thread_id)[-1])
            last_attempt_data = self._event_data(attempt_events[-1])
        if last_attempt_data is None:
            raise ConversationConflict("bestandsbatch heeft geen uitvoeringspoging")
        event_type = native.conversation_batch("finish", last_attempt_data)
        state = timeline.load(thread_id)
        timeline.transition(
            thread_id=thread_id,
            expected_revision=state.revision,
            checkpoint_id=f"{thread_id}:completed",
            operation_id=self._file_batch_operation_id(turn),
            phase="file_batch_completed",
            status="completed",
            event_type=event_type,
            occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
            data={
                "attempt_count": len(attempt_events),
                "failures": last_attempt_data["failures"],
                "source_message_id": turn.message_id,
                "successes": last_attempt_data["successes"],
            },
        )

    @staticmethod
    def _validated_file_batch_arguments(
        raw: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return _actions().conversation_arguments("batch", raw)

    def _file_batch_receipt(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> ConversationActionReceipt:
        return _actions().conversation_receipt("batch", turn, events)

    def _execute_document_task(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        arguments = self._validated_document_task_arguments(call.arguments)
        timeline = self._timeline(turn)
        thread_id = self._document_episode_thread_id(turn)
        events = timeline.events(thread_id)
        existing = self._document_receipt_for_turn(turn, events)
        if existing is not None:
            return existing
        data, event_type = _actions().conversation_checkpoint(self, turn, call, arguments, events)
        if not events:
            if arguments["mode"] != "start_new":
                raise ConversationConflict(
                    "documenttaak kan niet zonder begin hervatten"
                )
            timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"{thread_id}:1",
                occurred_at=self._timestamp(turn),
                data=data,
                event_type=event_type,
                phase="document_task_checkpointed",
                status="active",
                operation_id=self._document_episode_operation_id(turn),
            )
        else:
            state = timeline.load(thread_id)
            timeline.transition(
                thread_id=thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"{thread_id}:{state.revision + 1}",
                operation_id=self._document_episode_operation_id(turn),
                phase="document_task_checkpointed",
                status="active",
                event_type=event_type,
                occurred_at=self._timestamp(turn),
                data=data,
            )
        receipt = self._document_receipt_for_turn(turn, timeline.events(thread_id))
        if receipt is None:
            raise ConversationConflict("documenttaakcheckpoint ontbreekt")
        return receipt

    @staticmethod
    def _validated_document_task_arguments(
        raw: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return _actions().conversation_arguments("document", raw)

    @staticmethod
    def _validate_completed_document(content: str) -> None:
        return _actions().conversation_document(content)

    @staticmethod
    def _document_receipt_for_turn(
        turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> ConversationActionReceipt | None:
        return _actions().conversation_receipt("document", turn, events)

    @staticmethod
    def _current_document_task(
        events: tuple[TimelineEvent, ...]
    ) -> dict[str, JsonValue] | None:
        return _actions().conversation_current_document(events)

    def _execute_research(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt:
        if self._research is None:
            raise ConversationConflict("current research action is unavailable")
        arguments = self._validated_research_arguments(call.arguments)
        timeline = self._timeline(turn)
        thread_id = self._research_thread_id(turn)
        operation_id = self._research_operation_id(turn)
        admission: dict[str, JsonValue] = {
            "action_call_id": call.call_id,
            "action_name": call.name,
            "arguments": arguments,
            "conversation_id": turn.conversation_id,
            "principal_id": turn.principal_id,
            "source_message_id": turn.message_id,
        }
        events = self._admit_action(timeline, turn, thread_id, admission, checkpoint="admitted",
            event_type="CURRENT_RESEARCH_ADMITTED", phase="research_admitted",
            operation_id=operation_id, conflict="current research replay differs")
        self._resume_research(turn, events)
        return self._research_receipt(turn, timeline.events(thread_id))

    def _resume_research(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> None:
        if self._research is None or not events:
            raise ConversationConflict("current research cannot resume")
        admission = self._event_data(events[0])
        expected = {
            "action_name": _CURRENT_RESEARCH_ACTION,
            "conversation_id": turn.conversation_id,
            "principal_id": turn.principal_id,
            "source_message_id": turn.message_id,
        }
        if any(admission.get(key) != value for key, value in expected.items()):
            raise ConversationConflict("current research scope differs")
        raw_arguments = admission.get("arguments")
        if not isinstance(raw_arguments, dict):
            raise ConversationConflict("current research admission is malformed")
        arguments = self._validated_research_arguments(raw_arguments)
        timeline = self._timeline(turn)
        thread_id = self._research_thread_id(turn)
        state = timeline.load(thread_id)
        if state.status in {"completed", "needs_help"}:
            return
        try:
            artifact = self._research.research_current_options(
                question=arguments["question"],
                title=arguments["title"],
                options=tuple(arguments["options"]),  # type: ignore[arg-type]
                researched_at=turn.occurred_at,
                **({"research_mode": arguments["research_mode"]} if "research_mode" in arguments else {}),
            )
        except Exception as error:
            failed = timeline.record_recovery_failure(
                thread_id=thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"{thread_id}:failed:{state.revision + 1}",
                operation_id=self._research_operation_id(turn),
                error_text=type(error).__name__,
                occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
                **({"model_usage": error.model_usage}
                   if isinstance(getattr(error, "model_usage", None), ConversationModelUsage) else {}),
            )
            if failed.status != "needs_help":
                raise
            return
        data: dict[str, JsonValue] = {
            "content": artifact.content,
            "content_sha256": artifact.content_sha256,
            "media_type": "text/markdown",
            "provider": artifact.provider,
            "question": artifact.question,
            "researched_at": artifact.researched_at,
            "sources": [
                {"title": source.title, "url": source.url}
                for source in artifact.sources
            ],
            "title": artifact.title,
            "utf8_byte_length": len(artifact.content.encode("utf-8")),
            "model_usage": artifact.usage.to_wire(),
        }
        timeline.transition(
            thread_id=thread_id,
            expected_revision=state.revision,
            checkpoint_id=f"{thread_id}:completed",
            operation_id=self._research_operation_id(turn),
            phase="research_completed",
            status="completed",
            event_type="CURRENT_RESEARCH_COMPLETED",
            occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
            data=data,
        )

    def _research_receipt(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...]
    ) -> ConversationActionReceipt:
        return _actions().conversation_receipt("research", turn, events)

    @staticmethod
    def _durable_goal_id(turn: ConversationTurn) -> str:
        return (
            "durable-goal:"
            + hashlib.sha256(
                canonical_json_bytes(
                    {
                        "conversation_id": turn.conversation_id,
                        "message_id": turn.message_id,
                        "principal_id": turn.principal_id,
                    }
                )
            ).hexdigest()[:40]
        )

    def _link_to_conversation(
        self, turn: ConversationTurn, receipt: ConversationActionReceipt
    ) -> None:
        timeline = self._timeline(turn)
        thread_id = f"conversation:{turn.message_id}"
        data: dict[str, JsonValue] = {
            "action_name": receipt.call.name,
            "conversation_id": turn.conversation_id,
            "intent_id": str(receipt.output["intent_id"]),
            "kind": "conversation_action_link",
            "message_id": turn.message_id,
            "principal_id": turn.principal_id,
        }
        for event in timeline.events(thread_id):
            if event.event_type != "PERSONAL_INTENT_LINKED":
                continue
            durable = self._event_data(event)
            if durable != data:
                raise ConversationConflict("conversation action link differs")
            return
        state = timeline.load(thread_id)
        try:
            timeline.transition(
                thread_id=thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"conversation:{turn.message_id}:intent-linked",
                operation_id=str(receipt.output["intent_id"]),
                phase="intent_linked",
                status="active",
                event_type="PERSONAL_INTENT_LINKED",
                occurred_at=self._timestamp(turn),
                data=data,
            )
        except CheckpointConflict:
            for event in timeline.events(thread_id):
                if (
                    event.event_type == "PERSONAL_INTENT_LINKED"
                    and self._event_data(event) == data
                ):
                    return
            raise ConversationConflict(
                "conversation action link raced without a matching event"
            ) from None

    def _receipt_from_event(
        self,
        turn: ConversationTurn,
        event: TimelineEvent,
        *,
        disposition: str,
    ) -> ConversationActionReceipt:
        return _actions().conversation_intent(self, turn, event, disposition)

    @staticmethod
    def _event_data(event: TimelineEvent) -> dict[str, JsonValue]:
        return _actions().conversation_event(event)

    @staticmethod
    def _validated_arguments(
        raw: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return _actions().conversation_arguments("personal", raw)

    @staticmethod
    def _validated_observation_identity_correction_arguments(
        raw: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return _actions().conversation_arguments("correction", raw)

    @staticmethod
    def _validated_research_arguments(
        raw: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return _actions().conversation_arguments("research", raw)

    @staticmethod
    def _research_artifact_from_event(event: TimelineEvent) -> ResearchArtifact:
        return _actions().conversation_artifact(event)

    @staticmethod
    def _timestamp(turn: ConversationTurn) -> datetime:
        return datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00"))

    @staticmethod
    def _intent_id(turn: ConversationTurn) -> str:
        return _turn_id(turn, "personal_interest", "personal-interest:", "person")

    @staticmethod
    def _native_intent_id(turn: ConversationTurn) -> str:
        return "personal-interest:" + hashlib.sha256(canonical_json_bytes([
            "ordinary-conversation-initiative:v1", turn.tenant_id, turn.installation_id,
            turn.principal_id, turn.conversation_id, turn.message_id,
        ])).hexdigest()

    @classmethod
    def _intent_thread_id(cls, turn: ConversationTurn) -> str:
        return f"intent:{cls._intent_id(turn)}"

    @staticmethod
    def _fanout_operation_id(turn: ConversationTurn) -> str:
        return _turn_id(turn, "fanout_delivery", "fanout-delivery:", "person")

    @staticmethod
    def _research_operation_id(turn: ConversationTurn) -> str:
        return _turn_id(turn, "current_research", "current-research:", "person")

    @classmethod
    def _research_thread_id(cls, turn: ConversationTurn) -> str:
        return f"research:{cls._research_operation_id(turn)}"

    @staticmethod
    def _document_episode_operation_id(turn: ConversationTurn) -> str:
        return _turn_id(turn, "document_work_episode", "document-work:", "document")

    @classmethod
    def _document_episode_thread_id(cls, turn: ConversationTurn) -> str:
        return f"work:{cls._document_episode_operation_id(turn)}"

    @staticmethod
    def _document_task_id(turn: ConversationTurn) -> str:
        return _turn_id(turn, "document_task", "document-task:", "document_task")

    @staticmethod
    def _file_batch_operation_id(turn: ConversationTurn) -> str:
        return _turn_id(turn, "text_to_markdown_batch", "file-batch:", "project")

    @classmethod
    def _file_batch_thread_id(cls, turn: ConversationTurn) -> str:
        return f"work:{cls._file_batch_operation_id(turn)}"

    @staticmethod
    def _validated_file_edit_operation_id(turn: ConversationTurn) -> str:
        return _turn_id(
            turn, "validated_text_file_edit", "validated-file-edit:", "project"
        )

    @classmethod
    def _validated_file_edit_thread_id(cls, turn: ConversationTurn) -> str:
        return f"work:{cls._validated_file_edit_operation_id(turn)}"

    @staticmethod
    def _repository_improvement_operation_id(turn: ConversationTurn) -> str:
        return _turn_id(
            turn,
            "self_chosen_repository_improvement",
            "repository-improvement:",
            "project",
        )

    @classmethod
    def _repository_improvement_thread_id(cls, turn: ConversationTurn) -> str:
        return f"work:{cls._repository_improvement_operation_id(turn)}"

    @staticmethod
    def _observation_identity_correction_thread_id(turn: ConversationTurn) -> str:
        return _turn_id(
            turn,
            "observation_identity_correction",
            "memory:observation-identity:",
            "project",
        )

    def _timeline(self, turn: ConversationTurn) -> PostgresOperationalTimeline:
        return self._timeline_for(turn.tenant_id, turn.installation_id)

    def _timeline_for(
        self, tenant_id: str, installation_id: str
    ) -> PostgresOperationalTimeline:
        return PostgresOperationalTimeline(
            self._engine,
            TimelineScope.for_installation(tenant_id, installation_id),
        )


class PostgresPersonalInterestStore:
    """Lease initiatives and recover durable personal explorations."""

    _PREFIX = "intent:personal-interest:"

    def __init__(self, engine: sa.Engine, *, lease_seconds: int = 90) -> None:
        if not 10 <= lease_seconds <= 600:
            raise ValueError("personal exploration lease must be 10..600 seconds")
        self._actions = PostgresConversationActions(engine)
        self._lease_seconds = lease_seconds

    def claim_next(
        self, *, tenant_id: str, installation_id: str, now: datetime
    ) -> PersonalInterestClaim | None:
        phases = ("intent_adopted", "exploration_claimed")
        statuses = ("active", "failed", "waiting_for_proof")
        event_type = "PERSONAL_EXPLORATION_CLAIMED"
        timeline = self._actions._timeline_for(tenant_id, installation_id)
        candidates = timeline.list_checkpoints(
            thread_prefix=self._PREFIX,
            phases=phases,
            statuses=statuses,
            updated_before=now,
        )
        for state in candidates:
            if state.status == "waiting_for_proof":
                if state.deadline is None or state.deadline > now:
                    continue
                failed = timeline.record_recovery_failure(
                    thread_id=state.thread_id,
                    expected_revision=state.revision,
                    checkpoint_id=f"{state.thread_id}:lease-expired:{state.revision + 1}",
                    operation_id=state.operation_id,
                    error_text="personal exploration lease expired",
                    occurred_at=now,
                )
                if failed.status == "needs_help":
                    continue
                state = failed
            events = timeline.events(state.thread_id)
            source = self._claim_from_events(
                tenant_id, installation_id, events, state.revision + 1
            )
            operation_id = source.intent_id
            data = {
                "intent_id": source.intent_id,
                "question": source.question,
                "title": source.title,
            }
            try:
                claimed = timeline.transition(
                    thread_id=state.thread_id,
                    expected_revision=state.revision,
                    checkpoint_id=f"{state.thread_id}:exploration:{state.revision + 1}",
                    operation_id=operation_id,
                    phase="exploration_claimed",
                    status="waiting_for_proof",
                    event_type=event_type,
                    occurred_at=now,
                    deadline=now + timedelta(seconds=self._lease_seconds),
                    retry_count=state.retry_count,
                    last_error_fingerprint=state.last_error_fingerprint,
                    data=data,
                )
            except CheckpointConflict:
                continue
            return PersonalInterestClaim(
                **{
                    field: getattr(source, field)
                    for field in source.__dataclass_fields__
                    if field != "revision"
                },
                revision=claimed.revision,
            )
        return None

    def _transition(
        self,
        interest: PersonalInterestClaim,
        *,
        expected_revision: int,
        checkpoint: str,
        phase: str,
        status: str,
        event_type: str,
        now: datetime,
        data: dict[str, JsonValue],
    ):
        timeline = self._actions._timeline_for(
            interest.tenant_id, interest.installation_id
        )
        return timeline.transition(
            thread_id=interest.thread_id,
            expected_revision=expected_revision,
            checkpoint_id=f"{interest.thread_id}:{checkpoint}",
            operation_id=interest.intent_id,
            phase=phase,
            status=status,
            event_type=event_type,
            occurred_at=now,
            data=data,
        )

    def mark_projected(self, completed: CompletedPersonalExploration, *, now: datetime) -> None:
        interest = completed.claim
        data = {
            "document_id": f"{interest.intent_id}:exploration:v1",
            "exploration_sha256": completed.exploration.text_sha256,
            "intent_id": interest.intent_id,
        }
        self._transition(
            interest,
            expected_revision=completed.revision,
            checkpoint="exploration-projected",
            phase="exploration_projected",
            status="completed",
            event_type="PERSONAL_EXPLORATION_PROJECTED",
            now=now,
            data=data,
        )

    def record_failure(self, claim: PersonalInterestClaim, error: Exception, *, now: datetime) -> None:
        interest = claim
        timeline = self._actions._timeline_for(
            interest.tenant_id, interest.installation_id
        )
        timeline.record_recovery_failure(
            thread_id=interest.thread_id,
            expected_revision=claim.revision,
            checkpoint_id=(
                f"{interest.thread_id}:exploration-failed:{claim.revision + 1}"
            ),
            operation_id=interest.intent_id,
            error_text=f"{type(error).__name__}: {error}",
            occurred_at=now,
        )

    @staticmethod
    def _latest_event(
        events: tuple[TimelineEvent, ...], event_type: str
    ) -> TimelineEvent | None:
        return next(
            (event for event in reversed(events) if event.event_type == event_type),
            None,
        )

    def _completed_events(
        self, *, tenant_id: str, installation_id: str, now: datetime
    ) -> tuple[CheckpointState, tuple[TimelineEvent, ...]] | None:
        timeline = self._actions._timeline_for(tenant_id, installation_id)
        states = timeline.list_checkpoints(
            thread_prefix=self._PREFIX,
            phases=("exploration_completed",),
            statuses=("active",),
            updated_before=now,
        )
        if not states:
            return None
        return states[0], timeline.events(states[0].thread_id)

    def complete_native(self, claim, reply, *, now):
        if reply.provider in {"runtime:conversation-limit", "runtime:conversation-stop"}:
            return self.block_native(claim, RuntimeError(reply.text), now=now)
        return self._transition(claim, expected_revision=claim.revision,
            checkpoint="initiative-completed", phase="initiative_completed", status="completed",
            event_type="PERSONAL_INITIATIVE_COMPLETED", now=now,
            data={"intent_id": claim.intent_id, "origin": "eva_initiative",
                  "content": reply.text, "content_sha256": reply.text_sha256,
                  "filename": "initiatief-resultaat.md", "provider": reply.provider,
                  "conversation_id": reply.conversation_id, "message_id": reply.message_id,
                  "model_usage": reply.model_usage.to_wire()})

    def block_native(self, claim, error, *, now):
        try:
            return self._transition(claim, expected_revision=claim.revision,
                checkpoint="initiative-blocked", phase="initiative_blocked", status="needs_help",
                event_type="PERSONAL_INITIATIVE_BLOCKED", now=now,
                data={"intent_id": claim.intent_id, "reason": str(error)[:800],
                      "origin": "eva_initiative"})
        except CheckpointConflict:
            # Owner stop or a newer lease won; never overwrite that decision.
            return None

    def completed_unprojected(
        self, *, tenant_id: str, installation_id: str, now: datetime
    ) -> CompletedPersonalExploration | None:
        candidate = self._completed_events(
            tenant_id=tenant_id, installation_id=installation_id, now=now
        )
        if candidate is None:
            return None
        state, events = candidate
        claim = self._claim_from_events(
            tenant_id, installation_id, events, state.revision
        )
        completed = self._latest_event(events, "PERSONAL_EXPLORATION_COMPLETED")
        if completed is None:
            raise ConversationConflict("completed exploration has no result event")
        data = PostgresConversationActions._event_data(completed)
        text = data.get("exploration_text")
        provider = data.get("provider")
        expected_hash = data.get("exploration_sha256")
        if (
            not isinstance(text, str)
            or not isinstance(provider, str)
            or hashlib.sha256(text.encode("utf-8")).hexdigest() != expected_hash
        ):
            raise ConversationConflict("completed exploration result differs")
        return CompletedPersonalExploration(
            claim,
            PersonalInterestExploration(text, provider),
            state.revision,
        )

    def complete(
        self,
        claim: PersonalInterestClaim,
        exploration: PersonalInterestExploration,
        *,
        now: datetime,
    ) -> CompletedPersonalExploration:
        completed = self._transition(
            claim,
            expected_revision=claim.revision,
            checkpoint="exploration-completed",
            phase="exploration_completed",
            status="active",
            event_type="PERSONAL_EXPLORATION_COMPLETED",
            now=now,
            data={
                "exploration_sha256": exploration.text_sha256,
                "exploration_text": exploration.text,
                "intent_id": claim.intent_id,
                "provider": exploration.provider,
            },
        )
        return CompletedPersonalExploration(claim, exploration, completed.revision)

    @staticmethod
    def _claim_from_events(
        tenant_id: str,
        installation_id: str,
        events: tuple[TimelineEvent, ...],
        revision: int,
    ) -> PersonalInterestClaim:
        return _actions().conversation_claim(tenant_id, installation_id, events, revision)


__all__ = [
    'PostgresConversationActions',
    'PostgresPersonalInterestStore',
]
