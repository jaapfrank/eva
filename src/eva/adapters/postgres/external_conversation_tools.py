"""Provider-neutral durable execution for model-chosen external tools."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from collections.abc import Callable, Coroutine, Iterator
from datetime import datetime
import re
from typing import cast

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    PostgresOperationalTimeline,
    TimelineEvent,
    TimelineScope,
    external_timeline_scope,
)
from eva.adapters.postgres.scope import try_execution_lock
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.application.cancellation import check_cancellation
from eva.application.task_runtime import engine as _native
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationExternalToolPlanner,
    ConversationToolPreparation,
    ConversationTurn,
)
from eva.application.orchestration import (
    AsyncToolPort,
    OperationalTimelinePort,
    ToolRequest,
    ToolDispatchResult,
    ToolProofObservation,
    VerifiedToolOrchestrator,
)
from eva.contracts.base import JsonValue, validate_json_value as validate_json_value
from eva.contracts.canonical_json import canonical_json_bytes as canonical_json_bytes


_TERMINAL_EVENTS = {
    "RECOVERY_FAILED",
    "RECOVERY_NEEDS_HELP",
    "STATE_VERIFICATION_CONFLICT",
    "STATE_VERIFICATION_TIMED_OUT",
    "STATE_VERIFIED",
    "TOOL_REJECTED",
}


class PostgresExternalConversationTools:
    """Persist admission, execution and proof without knowing the provider."""

    supports_indexed_steps = True

    def __init__(
        self,
        engine: sa.Engine,
        planner: ConversationExternalToolPlanner,
        provider: AsyncToolPort,
        *,
        authorize_turn: Callable[[ConversationTurn], None] | None = None,
        authorize_shared_turn: Callable[[ConversationTurn], None] | None = None,
        configuration_sha256: str | None = None,
        preparation_call_resolver: Callable[[ConversationTurn, ConversationActionCall, int], ConversationActionCall] | None = None,
        allow_historical_receipt: bool = True,
    ) -> None:
        action_names = planner.action_names
        if (
            not action_names
            or len(set(action_names)) != len(action_names)
            or any(not name or len(name) > 120 for name in action_names)
        ):
            raise ValueError("external tool planner action names are invalid")
        self._preparation_call_resolver = preparation_call_resolver
        self._engine = engine
        self._planner = planner
        self._provider = provider
        self._authorize_turn = authorize_turn
        self._authorize_shared_turn = authorize_shared_turn
        self._allow_historical_receipt = allow_historical_receipt
        if configuration_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", configuration_sha256):
            raise ValueError("provider configuration fingerprint is invalid")
        self._configuration_sha256 = configuration_sha256
        self._action_names = action_names

    def with_preparation_call_resolver(self, resolver):
        """Clone this route while preserving provider authority and durable identity."""
        return type(self)(self._engine, self._planner, self._provider,
            authorize_turn=self._authorize_turn, authorize_shared_turn=self._authorize_shared_turn,
            configuration_sha256=self._configuration_sha256,
            preparation_call_resolver=resolver,
            allow_historical_receipt=self._allow_historical_receipt)

    def _prepare(self, turn, call, step_index):
        prepared_call = (call if self._preparation_call_resolver is None else
                         self._preparation_call_resolver(turn, call, step_index))
        if prepared_call.call_id != call.call_id or prepared_call.name != call.name:
            raise ConversationConflict("external preparation changed call identity")
        return asyncio.run(self._planner.prepare(turn, prepared_call))

    @property
    def action_names(self) -> tuple[str, ...]:
        return self._action_names

    def contact_reply_allowed(self, turn, receipt):
        """Let the owning provider classify a result, retaining current authority."""
        return _native().journal_permit(self, turn, receipt, False)

    def silent_completion_allowed(self, turn, receipts):
        """Presentation may stop only at this turn's unchanged verified receipt."""
        return _native().journal_permit(self, turn, receipts, True)

    def reuse_verified_action(self, turn):
        prepare = getattr(self._planner, "prepare_reusable", None)
        if not callable(prepare):
            return None
        check_cancellation()

        def retained(source, thread, admission):
            return _native().journal_reusable(self, turn, source, thread, admission)

        pending = prepare(turn, retained)
        if not isinstance(pending, Coroutine):
            raise ConversationConflict("cached interpretation preparation is malformed")
        chosen: object = asyncio.run(pending)
        if chosen is None:
            return None
        self._ensure_running(turn)
        if not isinstance(chosen, tuple) or len(chosen) != 2:
            raise ConversationConflict("cached interpretation is malformed")
        call, preparation = chosen
        if (not isinstance(call, ConversationActionCall) or call.name not in self.action_names
                or not isinstance(preparation, ConversationToolPreparation)):
            raise ConversationConflict("cached interpretation is malformed")
        from eva.application.initiative_execution import authorize_initiative_action
        authorize_initiative_action(turn, call.name)
        with self._execution_lock(self._thread_id(turn, call.name)):
            return self._execute(turn, call, step_index=0, preparation=preparation)

    def conversation_instructions(self, turn, available_names):
        names = tuple(name for name in available_names if name in self.action_names)
        guidance = getattr(self._planner, "conversation_instructions", None)
        if not names or not callable(guidance) or not self.available_for(turn):
            return ()
        values = guidance(turn, names)
        if (not isinstance(values, tuple) or any(not isinstance(v, str)
                or not v.strip() or len(v.encode("utf-8")) > 4096 for v in values)):
            raise ConversationConflict("external tool instructions are malformed")
        return values

    def available_for(self, turn: ConversationTurn) -> bool:
        """Filter model offerings; execution still rechecks authorization."""
        try:
            self._authorize(turn)
        except ConversationConflict:
            return False
        return True

    def can_continue_after(self, turn, receipt):
        """Recheck the original grant before offering an independent read."""
        from eva.application.read_alternative import alternative_read
        if turn.audience.kind != "private_person" or receipt.call.name not in self.action_names:
            return False
        return (alternative_read((receipt,), ("read_home_assistant_inventory",
                "read_home_assistant_state", "home_assistant_request", "discover_connector_tools")) is not None
                and self.available_for(turn))

    def historical_receipt(self, current, source, thread_id, admission):
        """Read an already terminal receipt under this provider's current grant."""
        return _native().journal_history(self, current, source, thread_id, admission)

    def archive_model_context(self, turn: ConversationTurn, index: dict) -> dict:
        """Host-only metadata copy using the existing scoped immutable reader."""
        from eva.adapters.postgres.connector_results import ConnectorResults
        digest, command = _native().journal_archive(self, turn, index)
        capture = ConnectorResults(self._timeline(turn), turn, self._ensure_running)
        with self._execution_lock("model-context-index:" + capture.owner + ":" + digest):
            output = capture.call(command, "historical_context_index_v1", lambda: index)
            manifest = capture.manifest(command, "historical_context_index_v1", output)
        manifest.update(preview="", preview_omitted=True)
        return manifest

    def active_context(self, turn: ConversationTurn) -> tuple[str, ...]:
        provider_context = getattr(self._planner, "active_context", None)
        if provider_context is None:
            return ()
        context = provider_context(turn)
        if not isinstance(context, tuple) or any(
            not isinstance(value, str) or not value.strip() for value in context
        ):
            raise ConversationConflict("external tool context is malformed")
        return context

    def pending(
        self, turn: ConversationTurn, *, step_index: int = 0
    ) -> ConversationActionReceipt | None:
        native = _native()
        candidate = native.journal_pending(self, turn, step_index)
        if candidate is None:
            return None
        timeline, thread_id = candidate
        with self._execution_lock(thread_id):
            return native.journal_resume(self, turn, timeline, thread_id, step_index)

    def _resume_receipt(self, turn, timeline, thread_id, events, action_name, step_index):
        if events[-1].event_type not in _TERMINAL_EVENTS:
            self._resume(turn, action_name, events, step_index)
            events = timeline.events(thread_id)
        return self._receipt(turn, events, step_index)

    def execute(
        self, turn: ConversationTurn, call: ConversationActionCall,
        *, step_index: int = 0,
    ) -> ConversationActionReceipt:
        check_cancellation()
        from eva.application.initiative_execution import authorize_initiative_action
        authorize_initiative_action(turn, call.name)
        self._validate_step_index(step_index)
        if call.name not in self.action_names:
            raise ConversationConflict(f"external tool {call.name!r} is unavailable")
        self._authorize(turn)
        if getattr(self._provider, "supports_stored_results", False) and call.name == "use_connector_tool":
            from eva.adapters.postgres.connector_results import (
                READER_PREFIX,
            )
            from eva.providers.mcp_discovery import _arguments
            reader, arguments = _arguments(call)
            if reader.startswith(READER_PREFIX):
                with self._execution_lock(self._thread_id(turn, call.name, step_index)):
                    return self._execute_selection(turn, call, step_index)
        # Preserve clarification before storage access for the initial action.
        preparation = (
            self._prepare(turn, call, step_index) if step_index == 0 else None
        )
        # Hold a database session lock across dispatch/readback. A concurrent
        # retry must not mistake an in-flight dispatch for a crashed worker.
        with self._execution_lock(self._thread_id(turn, call.name, step_index)):
            return self._execute(
                turn, call, step_index=step_index, preparation=preparation
            )

    def _execute_selection(self, turn, call, step_index):
        """Replay a local read in the same indexed slot as ordinary tool actions."""
        return _native().journal_selection(self, turn, call, step_index)

    def _execute(
        self, turn: ConversationTurn, call: ConversationActionCall,
        *, step_index: int, preparation: ConversationToolPreparation | None,
    ) -> ConversationActionReceipt:
        self._authorize(turn)
        timeline = self._timeline(turn)
        thread_id = self._thread_id(turn, call.name, step_index)
        existing = timeline.events(thread_id)
        if existing and existing[0].event_type == "CONNECTOR_SELECTION_ADMITTED":
            return self._execute_selection(turn, call, step_index)
        if step_index and existing:
            admission = self._event_data(existing[0])
            if (admission.get("action_call_id") != call.call_id or admission.get("action_name") != call.name
                    or admission.get("action_arguments") != call.arguments):
                raise ConversationConflict("external tool replay differs")
            return self._resume_receipt(turn, timeline, thread_id, existing, call.name, step_index)
        if preparation is None:
            preparation = self._prepare(turn, call, step_index)
        self._ensure_running(turn)
        request, admission = _native().journal_admission(self, turn, call, step_index, preparation, existing)
        try:
            timeline.create_thread(
                thread_id=request.thread_id,
                checkpoint_id=f"{request.checkpoint_prefix}:admitted",
                occurred_at=self._timestamp(turn),
                data=admission,
                event_type="TOOL_REQUEST_ADMITTED",
                phase="admitted",
                status="active",
                operation_id=request.operation_id,
            )
        except CheckpointConflict:
            events = timeline.events(request.thread_id)
            state = timeline.load(request.thread_id)
            if (
                state.operation_id != request.operation_id
                or not events
                or self._event_data(events[0]) != admission
            ):
                raise ConversationConflict("external tool replay differs") from None
        self._ensure_running(turn)
        asyncio.run(self._orchestrator(turn, timeline).run(request))
        return self._receipt(turn, timeline.events(request.thread_id), step_index)

    def _resume(
        self,
        turn: ConversationTurn,
        action_name: str,
        events: tuple[TimelineEvent, ...],
        step_index: int = 0,
    ) -> None:
        if not events or events[0].event_type != "TOOL_REQUEST_ADMITTED":
            raise ConversationConflict("external tool admission is missing")
        admission = self._event_data(events[0])
        self._ensure_running(turn)
        request = self._request_from_admission(turn, action_name, admission, step_index)
        asyncio.run(
            self._orchestrator(turn, self._timeline(turn)).run(request)
        )

    def _receipt(
        self, turn: ConversationTurn, events: tuple[TimelineEvent, ...],
        step_index: int = 0,
        *, project: bool = True,
    ) -> ConversationActionReceipt:
        return _native().journal_receipt(self, turn, events, step_index, project)

    def _project_observation(self, turn, receipt, step_index, key):
        return _native().journal_projection(self, turn, receipt, step_index, key)

    def _body_presentation(self, turn, receipt, step_index):
        return _native().journal_projection(self, turn, receipt, step_index, None)

    def _request_from_admission(
        self,
        turn: ConversationTurn,
        action_name: str,
        admission: dict[str, JsonValue],
        step_index: int = 0,
        *, historical: bool = False,
    ) -> ToolRequest:
        return _native().journal_request(self, turn, action_name, step_index, admission, True, historical)

    def _request(
        self,
        turn: ConversationTurn,
        action_name: str,
        preparation: ConversationToolPreparation,
        step_index: int = 0,
    ) -> ToolRequest:
        return _native().journal_request(self, turn, action_name, step_index, preparation, False, False)

    def _orchestrator(
        self, turn: ConversationTurn, timeline: PostgresOperationalTimeline
    ) -> VerifiedToolOrchestrator:
        provider = self._provider
        authorize = self._authorize
        configuration_sha256 = self._configuration_sha256
        from eva.adapters.postgres.connector_results import ConnectorResults, result_capture
        capture = (ConnectorResults(timeline, turn, authorize)
                   if getattr(provider, "supports_stored_results", False) else None)

        def verify_configuration(request):
            # Old ordinary-turn receipts without fingerprints retain compatibility.
            # Native requests already require a non-null pinned mandate profile.
            if (configuration_sha256 is not None and request.tool_configuration_sha256 is not None
                    and request.tool_configuration_sha256 != configuration_sha256):
                raise ConversationConflict("provider configuration changed since admission")
        journal = PostgresConversationJournal(self._engine, external_timeline_scope(
            turn.tenant_id, turn.installation_id, "conversation stop scope is required",
        ))

        ensure_running = self._ensure_running

        class StopCheckedProvider:
            async def execute(self, request: ToolRequest) -> ToolDispatchResult:
                verify_configuration(request)
                check_cancellation()
                # Also covers a recovery dispatch after an observation. Readback
                # itself remains possible for an effect that already started.
                await asyncio.to_thread(authorize, turn)
                await asyncio.to_thread(journal.admit_dispatch, turn, request.operation_id)
                check_cancellation()
                from eva.application.initiative_execution import require_initiative_context
                guard = require_initiative_context(turn)
                if guard is not None:
                    await asyncio.to_thread(guard.authorize_request, request, phase="execute")
                from eva.application.background_execution import authorize_background_dispatch
                await asyncio.to_thread(authorize_background_dispatch, turn)
                check_cancellation()
                with result_capture(capture):
                    return await provider.execute(request)

            async def observe(
                self, request: ToolRequest, dispatch: ToolDispatchResult | None
            ) -> ToolProofObservation:
                verify_configuration(request)
                await asyncio.to_thread(authorize, turn)
                from eva.application.initiative_execution import require_initiative_context
                guard = require_initiative_context(turn)
                if guard is not None:
                    await asyncio.to_thread(guard.authorize_request, request, phase="observe")
                with result_capture(capture):
                    observed = await provider.observe(request, dispatch)
                    retry = getattr(provider, "recheck_conflict", None)
                    if (observed.disposition == "conflict" and guard is None and callable(retry)
                            and dispatch is not None and dispatch.accepted):
                        from eva.operations.aide2_practice import Readback, recheck_conflict
                        return await recheck_conflict(turn, request, observed, cast(Readback, retry), ensure_running)
                    return observed

        # The orchestrator only reads the frozen checkpoint/event views and
        # writes the supported waiting_for_proof, failed and completed statuses.
        return VerifiedToolOrchestrator(cast(OperationalTimelinePort, timeline), StopCheckedProvider())

    def _authorize(self, turn: ConversationTurn) -> None:
        from eva.application.initiative_execution import require_initiative_context
        require_initiative_context(turn)
        if turn.principal_id.startswith("telegram:"):
            suffix = turn.principal_id.removeprefix("telegram:")
            if suffix.isdigit():
                from eva.application.household_head_settings import HouseholdHeadSettings
                sender_info = HouseholdHeadSettings().resolve_telegram_sender(int(suffix))
                if sender_info["provisioned"] and (
                    not sender_info["admitted"] or sender_info["role"] == "gast"
                ):
                    raise ConversationConflict(
                        "external household tool requires admitted household membership"
                    )
        if self._authorize_turn is not None:
            self._authorize_turn(turn)
        elif turn.audience.kind != "private_person":
            # A shared dispatch grant does not opt into historical model context.
            if self._authorize_shared_turn is None:
                raise ConversationConflict("shared tool requires explicit audience authority")
            self._authorize_shared_turn(turn)

    def _ensure_running(self, turn: ConversationTurn) -> None:
        check_cancellation()
        self._authorize(turn)
        PostgresConversationJournal(self._engine, external_timeline_scope(
            turn.tenant_id, turn.installation_id, "conversation stop scope is required",
        )).ensure_running(turn)

    @contextmanager
    def _execution_lock(self, thread_id: str) -> Iterator[None]:
        with try_execution_lock(
            self._engine, f"eva:external-dispatch:{thread_id}"
        ) as acquired:
            if not acquired:
                raise ConversationConflict("external tool step is already running")
            yield

    @staticmethod
    def _validate_step_index(step_index: int) -> None:
        if type(step_index) is not int or step_index < 0:
            raise ValueError("external tool step index must be a nonnegative integer")

    @classmethod
    def _identity(
        cls, turn: ConversationTurn, action_name: str, step_index: int = 0
    ) -> str:
        from eva.application.background_execution import background_execution_namespace
        return cls._identity_in_namespace(turn, action_name, step_index,
                                          background_execution_namespace(turn))

    @classmethod
    def _historical_operation_id(cls, turn, action_name, admission, step_index=0):
        """Reconstruct a saved identity without borrowing the active job context."""
        identity = _native().journal_identity(turn, action_name, step_index, admission.get("execution_namespace"), True)
        return "external-tool:" + identity

    @classmethod
    def _identity_in_namespace(cls, turn, action_name, step_index, namespace):
        return _native().journal_identity(turn, action_name, step_index, namespace, False)

    @classmethod
    def _operation_id(
        cls, turn: ConversationTurn, action_name: str, step_index: int = 0
    ) -> str:
        return f"external-tool:{cls._identity(turn, action_name, step_index)}"

    @classmethod
    def _thread_id(
        cls, turn: ConversationTurn, action_name: str, step_index: int = 0
    ) -> str:
        return f"tool:{cls._operation_id(turn, action_name, step_index)}"

    @classmethod
    def _checkpoint_prefix(
        cls, turn: ConversationTurn, action_name: str, step_index: int = 0
    ) -> str:
        return f"checkpoint:{cls._operation_id(turn, action_name, step_index)}"

    @staticmethod
    def _timestamp(turn: ConversationTurn) -> datetime:
        return datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00"))

    @staticmethod
    def _event_data(event: TimelineEvent) -> dict[str, JsonValue]:
        data = event.payload.get("data")
        if not isinstance(data, dict):
            raise ConversationConflict("external tool event data is malformed")
        return data

    def _timeline(self, turn: ConversationTurn) -> PostgresOperationalTimeline:
        return PostgresOperationalTimeline(
            self._engine,
            TimelineScope.for_installation(turn.tenant_id, turn.installation_id),
        )


__all__ = ["PostgresExternalConversationTools"]
