from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa

import eva.adapters.postgres.conversation_actions as conversation_actions_module

from eva.adapters.connectors.home_assistant import (
    HomeAssistantConversationReadPlanner,
)
from eva.adapters.postgres.conversation_actions import (
    PostgresConversationActions,
    PostgresPersonalInterestStore,
)
from eva.adapters.postgres.external_conversation_tools import (
    PostgresExternalConversationTools,
)
from eva.adapters.postgres.operational_timeline import TimelineEvent
from eva.application.conversation import (
    ConversationConflict,
    ConversationActionCall,
    ConversationActionReceipt,
    ConversationClarificationRequired,
    ConversationObservationBinding,
    ConversationTurn,
)
from eva.application.personal_interests import (
    CompletedPersonalExploration,
    PersonalInterestClaim,
    PersonalInterestExploration,
)
from eva.application.delivery import (
    FanoutDeliveryRequest,
    FanoutDeliveryResult,
    FanoutRecipientReceipt,
)
from eva.application.durable_goals import DurableGoalSpec, DurableGoalState


NOW = datetime(2026, 8, 23, 14, 0, tzinfo=UTC)


def test_durable_turn_identifiers_remain_byte_equal_after_shared_derivation() -> None:
    turn = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "telegram:123",
        "telegram:123:9",
        "test",
        "2026-08-29T14:25:00Z",
        project_id="project",
    )
    expected = {
        "_document_episode_operation_id": "document-work:e26527c7cb2ebac692ca5986e3435f85",
        "_document_task_id": "document-task:0c1b5c743efe2ef443e09ba4944290b0",
        "_fanout_operation_id": "fanout-delivery:197936a99e2b5f2c2cf6aef1757bc4fc",
        "_file_batch_operation_id": "file-batch:2953c51ce77caee25034e51065c8a96a",
        "_intent_id": "personal-interest:eadd7f2b068d9fd4987faa479286bc3d",
        "_observation_identity_correction_thread_id": "memory:observation-identity:61d73df29f0600e5e60112d5f84e4897",
        "_repository_improvement_operation_id": "repository-improvement:40a7a9a340d3f0d09e717048738084c7",
        "_research_operation_id": "current-research:2420e50d0762dff9a05d63a67234616c",
        "_validated_file_edit_operation_id": "validated-file-edit:3f87371c0e0134708bd5a3c9e049b601",
    }
    assert {
        name: getattr(PostgresConversationActions, name)(turn) for name in expected
    } == expected


def test_home_assistant_ambiguous_read_requests_a_natural_clarification() -> None:
    class HomeAssistant:
        async def resolve_light(self, target):  # type: ignore[no-untyped-def]
            assert target == "licht in de overkapping"
            raise ValueError("Home Assistant light target is unknown or ambiguous")

    engine = sa.create_engine("sqlite://")
    actions = PostgresConversationActions(
        engine,
        external_tools=(
            PostgresExternalConversationTools(
                engine,
                HomeAssistantConversationReadPlanner(
                    HomeAssistant(),  # type: ignore[arg-type]
                ),
                object(),  # type: ignore[arg-type]
            ),
        ),
    )
    with pytest.raises(
        ConversationClarificationRequired,
        match=r"Welke lamp bedoel je precies\?",
    ):
        actions.execute(
            ConversationTurn.private(
                "tenant",
                "installation",
                "jaap",
                "conversation",
                "message:ambiguous-light",
                "Staat het licht in de overkapping aan?",
                "2026-08-23T14:00:00Z",
            ),
            ConversationActionCall(
                "call:ambiguous-light",
                "read_home_assistant_state",
                {"entity_kind": "light", "target": "licht in de overkapping"},
            ),
        )


def test_home_assistant_read_only_policy_exposes_reads_but_refuses_effects() -> None:
    engine = sa.create_engine("sqlite://")
    actions = PostgresConversationActions(
        engine,
        external_tools=(
            PostgresExternalConversationTools(
                engine,
                HomeAssistantConversationReadPlanner(
                    object(),  # type: ignore[arg-type]
                ),
                object(),  # type: ignore[arg-type]
            ),
        ),
    )
    assert "read_home_assistant_state" in actions.action_names
    assert "read_home_assistant_history" in actions.action_names
    assert "set_home_assistant_light" not in actions.action_names
    assert "set_home_assistant_switch" not in actions.action_names
    with pytest.raises(Exception, match="unsupported conversation action"):
        actions.execute(
            ConversationTurn.private(
                "tenant",
                "installation",
                "jaap",
                "conversation",
                "message",
                "zet de lamp aan",
                "2026-08-23T14:00:00Z",
            ),
            ConversationActionCall(
                "call",
                "set_home_assistant_light",
                {"state": "on", "target": "woonkamer"},
            ),
        )


def test_external_tool_provider_registers_executes_and_resumes_without_core_branch() -> (
    None
):
    receipts: dict[str, ConversationActionReceipt] = {}

    class CalendarTools:
        action_names = ("lookup_calendar_slot",)

        def pending(self, turn):  # type: ignore[no-untyped-def]
            return receipts.get(turn.message_id)

        def execute(self, turn, call):  # type: ignore[no-untyped-def]
            assert call.name == "lookup_calendar_slot"
            receipt = ConversationActionReceipt(
                call,
                {
                    "available": True,
                    "contract": "EvaConversationActionReceipt/v1",
                    "durable": True,
                    "status": "observed",
                },
            )
            receipts[turn.message_id] = receipt
            return receipt

    provider = CalendarTools()
    actions = PostgresConversationActions(
        sa.create_engine("sqlite://"), external_tools=(provider,)
    )
    turn = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message:calendar",
        "Kan ik morgen om tien uur?",
        "2026-08-30T18:58:00Z",
    )
    call = ConversationActionCall(
        "call:calendar",
        "lookup_calendar_slot",
        {"starts_at": "2026-08-31T10:00:00+02:00"},
    )

    assert "lookup_calendar_slot" in actions.action_names
    receipt = actions.execute(turn, call)
    assert receipt.output["available"] is True
    assert actions.pending(turn) == receipt

    with pytest.raises(ValueError, match="duplicated"):
        PostgresConversationActions(
            sa.create_engine("sqlite://"), external_tools=(provider, provider)
        )


def test_validated_file_edit_action_requires_its_bounded_adapter() -> None:
    unavailable = PostgresConversationActions(sa.create_engine("sqlite://"))
    available = PostgresConversationActions(
        sa.create_engine("sqlite://"),
        validated_file_edit=object(),  # type: ignore[arg-type]
    )
    action = "edit_text_file_with_focused_validation"

    assert action not in unavailable.action_names
    assert action in available.action_names
    with pytest.raises(Exception, match="fields differ"):
        available.execute(
            ConversationTurn.private(
                "tenant",
                "installation",
                "jaap",
                "conversation",
                "message",
                "edit",
                "2026-08-23T14:00:00Z",
            ),
            ConversationActionCall("call", action, {"target_path": "project/a"}),
        )


def test_repository_improvement_requires_both_snapshot_adapter_and_chooser() -> None:
    engine = sa.create_engine("sqlite://")
    unavailable = PostgresConversationActions(engine)
    action = "improve_isolated_repository"

    assert action not in unavailable.action_names
    with pytest.raises(ValueError, match="configuration is incomplete"):
        PostgresConversationActions(
            engine,
            repository_improvement=object(),  # type: ignore[arg-type]
        )
    available = PostgresConversationActions(
        engine,
        repository_improvement=object(),  # type: ignore[arg-type]
        repository_improvement_model=object(),  # type: ignore[arg-type]
    )
    assert action in available.action_names


def test_fanout_action_reports_each_sink_without_resending_successes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Store:
        def __init__(self) -> None:
            self.request: FanoutDeliveryRequest | None = None
            self.results: dict[str, FanoutRecipientReceipt] = {}

        def admit(self, request: FanoutDeliveryRequest) -> str:
            self.request = request
            return "admitted"

        def find(self, *, operation_id, requested_by):
            assert self.request and (self.request.operation_id, self.request.requested_by) == (operation_id, requested_by)
            return self.request

        def result_for(self, request, recipient):  # type: ignore[no-untyped-def]
            assert request == self.request
            return self.results.get(recipient)

        def prepare(self, request, recipient):  # type: ignore[no-untyped-def]
            assert request == self.request
            return "prepared"

        def record(self, request, receipt):  # type: ignore[no-untyped-def]
            assert request == self.request
            self.results[receipt.recipient] = receipt
            return "recorded"

        def complete(self, request):  # type: ignore[no-untyped-def]
            return FanoutDeliveryResult(
                request, tuple(self.results[item] for item in request.recipients)
            )

    class Sink:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def readback(self, **_values):  # type: ignore[no-untyped-def]
            return None

        async def deliver(self, **values):  # type: ignore[no-untyped-def]
            recipient = values["recipient"]
            self.calls.append(recipient)
            rejected = recipient == "sink-c"
            return FanoutRecipientReceipt(
                recipient,
                values["idempotency_key"],
                values["message_sha256"],
                "rejected" if rejected else "accepted",
                None if rejected else f"provider:{recipient}",
                "recipient_rejected" if rejected else None,
                NOW,
            )

    store = Store()
    sink = Sink()
    monkeypatch.setattr(
        conversation_actions_module,
        "PostgresFanoutDeliveryStore",
        lambda *_args, **_kwargs: store,
    )
    actions = PostgresConversationActions(
        sa.create_engine("sqlite://"), fanout_delivery=sink
    )
    turn = ConversationTurn.private("tenant", "installation", "jaap", "conversation", "message-fanout",
                                    "Stuur Controlebericht naar sink-a, sink-b en sink-c.", "2026-08-24T07:00:00Z")
    for recipients, failure in ((["sink-a", " sink-a "], "duplicated"),
                                (["sink-a", "someone-else"], "explicit"),
                                (["sink-a", 1], "invalid")):
        with pytest.raises(ConversationConflict, match=failure):
            actions.execute(turn, ConversationActionCall("blocked", "deliver_test_message_fanout",
                            {"message": "Test", "recipients": [*recipients]}))
    assert not sink.calls
    receipt = actions.execute(
        turn,
        ConversationActionCall(
            "call-fanout",
            "deliver_test_message_fanout",
            {
                "message": "Controlebericht",
                "recipients": ["sink-a", "sink-b", "sink-c"],
            },
        ),
    )

    assert receipt.output["accepted_count"] == 2
    assert receipt.output["rejected_count"] == 1
    pending = actions.pending(turn)
    assert pending and pending.output == receipt.output and pending.call.arguments == receipt.call.arguments
    assert pending.call.call_id.startswith("fanout-call:")
    assert sink.calls == ["sink-a", "sink-b", "sink-c"]


def test_durable_goal_action_persists_one_wake_and_explicit_cancel_stops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Store:
        def __init__(self) -> None:
            self.goal: DurableGoalSpec | None = None
            self.state_value: DurableGoalState | None = None
            self.schedules = 0

        def admit(self, goal: DurableGoalSpec) -> str:
            self.goal = goal
            self.state_value = DurableGoalState(goal, "waiting")
            return "admitted"

        def schedule_wake(self, goal: DurableGoalSpec) -> str:
            assert goal == self.goal
            self.schedules += 1
            return "scheduled"

        def state(self, goal_id: str, owner_id: str):  # type: ignore[no-untyped-def]
            if self.goal is None:
                return None
            assert (goal_id, owner_id) == (self.goal.goal_id, self.goal.owner_id)
            return self.state_value

        def waiting(self, **_values):  # type: ignore[no-untyped-def]
            return (
                ()
                if self.goal is None or self.state_value.status != "waiting"
                else (self.goal,)
            )

        def cancel(self, goal_id, owner_id, reason, at):  # type: ignore[no-untyped-def]
            assert self.goal is not None
            assert (goal_id, owner_id) == (self.goal.goal_id, self.goal.owner_id)
            self.state_value = DurableGoalState(
                self.goal, "cancelled", cancellation_reason=reason
            )
            return "cancelled"

    store = Store()
    monkeypatch.setattr(
        conversation_actions_module,
        "PostgresDurableGoalStore",
        lambda *_args, **_kwargs: store,
    )
    actions = PostgresConversationActions(
        sa.create_engine("sqlite://"),
        durable_goal_provider="goal-test",
        durable_goal_recipients=("sink-a",),
    )
    turn = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message-goal",
        "Zodra release-1 ready is, maak één checklist en bezorg die aan sink-a.",
        "2026-08-24T07:00:00Z",
    )
    arguments = {
        "delivery_recipient": "sink-a",
        "description": "Maak na vrijgave één checklist",
        "pivot": None,
        "primary_instruction": "Maak één checklist",
        "wake_deadline": "2026-08-24T08:00:00Z",
        "wake_expected_value": "yes",
        "wake_field": "ready",
        "wake_resource": "release-1",
    }
    for delta, failure in (({"wake_deadline": "bad"}, "deadline is invalid"),
                           ({"wake_deadline": "2026-09-01T08:00:00Z"}, "outside"),
                           ({"delivery_recipient": "other"}, "not configured"),
                           ({"pivot": {}}, "pivot is incomplete"), ({"more": True}, "fields differ")):
        with pytest.raises(ConversationConflict, match=failure):
            actions.execute(turn, ConversationActionCall("invalid", "create_bounded_durable_goal", arguments | delta))
    assert store.schedules == 0
    receipt = actions.execute(
        turn,
        ConversationActionCall("call-goal", "create_bounded_durable_goal", arguments),
    )

    assert receipt.output["disposition"] == "scheduled"
    assert store.schedules == 1
    pending = actions.pending(turn)
    assert pending and pending.output["disposition"] == "already_scheduled"
    assert pending.call.arguments == arguments and store.schedules == 1
    cancel = ConversationActionCall("no", "cancel_active_durable_goal", {"reason": "Stop"})
    with pytest.raises(ConversationConflict, match="not explicit"):
        actions.execute(turn, cancel)
    with pytest.raises(ConversationConflict, match="exactly one"):
        other = ConversationTurn.private("tenant", "installation", "other", "private", "other", "Stop", turn.occurred_at)
        actions.execute(other, cancel)
    assert store.state_value and store.state_value.status == "waiting"

    cancelled = actions.execute(
        ConversationTurn.private(
            "tenant",
            "installation",
            "jaap",
            "conversation",
            "message-cancel",
            "Annuleer die afspraak, hij hoeft niet meer.",
            "2026-08-24T07:05:00Z",
        ),
        ConversationActionCall(
            "call-cancel", "cancel_active_durable_goal", {"reason": "Niet meer nodig"}
        ),
    )
    assert cancelled.output["status"] == "cancelled"
    assert store.state_value is not None
    assert store.state_value.delivery_status is None


def test_identity_correction_action_exists_only_for_a_bound_photo_region() -> None:
    actions = PostgresConversationActions(sa.create_engine("sqlite://"))
    plain = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message-plain",
        "Nee, via de Voice PE.",
        "2026-08-23T14:00:00Z",
    )
    bound = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message-bound",
        "Nee, dat is Mark.",
        "2026-08-23T14:00:01Z",
        observation_binding=ConversationObservationBinding(
            "telegram-photo:mark-1",
            "a" * 64,
            "b" * 64,
            "image/jpeg",
            "telegram:file:mark-1",
        ),
    )

    action = "record_observation_identity_correction"
    assert action not in actions.available_action_names(plain)
    assert action in actions.available_action_names(bound)
    with pytest.raises(Exception, match="requires a bound photo"):
        actions.execute(
            plain,
            ConversationActionCall("call", action, {"corrected_name": "Mark"}),
        )


def test_identity_retrieval_hint_is_scoped_to_the_exact_bound_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding = ConversationObservationBinding(
        "photo:mark",
        "a" * 64,
        "b" * 64,
        "image/jpeg",
        "object:mark",
    )
    turn = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message-query",
        "Wie is dit?",
        "2026-08-23T14:01:00Z",
        observation_binding=binding,
    )
    event = TimelineEvent(
        event_id=UUID(int=999),
        thread_id="memory:observation-identity:test",
        sequence=1,
        checkpoint_id="memory:observation-identity:test:recorded",
        operation_id="observation-identity:test",
        event_type="OBSERVATION_IDENTITY_CORRECTED",
        payload={
            "data": {
                "binding_sha256": binding.binding_sha256,
                "corrected_name": "Mark",
                "principal_id": "jaap",
                "project_id": None,
            }
        },
        payload_sha256="0" * 64,
        occurred_at=NOW,
    )

    class Timeline:
        def list_checkpoints(self, **_kwargs):  # type: ignore[no-untyped-def]
            return (SimpleNamespace(thread_id=event.thread_id),)

        def events(self, _thread_id):  # type: ignore[no-untyped-def]
            return (event,)

    actions = PostgresConversationActions(sa.create_engine("sqlite://"))
    monkeypatch.setattr(actions, "_timeline", lambda _turn: Timeline())

    assert actions.memory_query_hints(turn) == ("Mark",)
    other = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message-other",
        "En deze?",
        "2026-08-23T14:02:00Z",
        observation_binding=ConversationObservationBinding(
            "photo:other",
            "c" * 64,
            "d" * 64,
            "image/jpeg",
            "object:other",
        ),
    )
    assert actions.memory_query_hints(other) == ()


def _document_event(
    sequence: int, event_type: str, task_id: str, status: str
) -> TimelineEvent:
    content = f"# Werk {task_id}\n"
    return TimelineEvent(
        event_id=UUID(int=sequence),
        thread_id="work:episode",
        sequence=sequence,
        checkpoint_id=f"work:episode:{sequence}",
        operation_id="document-work:episode",
        event_type=event_type,
        payload={
            "data": {
                "action_call_id": f"call-{sequence}",
                "action_name": "checkpoint_document_task",
                "content": content,
                "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "conversation_id": "conversation",
                "filename": f"{task_id}.md",
                "mode": "start_new" if sequence < 3 else "continue_current",
                "principal_id": "jaap",
                "project_id": None,
                "source_message_id": f"message-{sequence}",
                "status": status,
                "task_id": task_id,
                "title": f"Werk {task_id}",
                "utf8_byte_length": len(content.encode()),
            }
        },
        payload_sha256="0" * 64,
        occurred_at=NOW,
    )


def test_document_focus_never_falls_back_to_an_older_unfinished_task() -> None:
    events = (
        _document_event(1, "DOCUMENT_TASK_STARTED", "oud", "active"),
        _document_event(2, "DOCUMENT_TASK_STARTED", "actueel", "active"),
    )

    current = PostgresConversationActions._current_document_task(events)

    assert current is not None
    assert current["task_id"] == "actueel"
    completed = (
        *events,
        _document_event(3, "DOCUMENT_TASK_COMPLETED", "actueel", "completed"),
    )
    assert PostgresConversationActions._current_document_task(completed) is None


def test_document_task_arguments_require_full_safe_markdown() -> None:
    with pytest.raises(Exception, match="bestandsnaam"):
        PostgresConversationActions._validated_document_task_arguments(
            {
                "content": "# Checklist",
                "filename": "../checklist.md",
                "mode": "start_new",
                "status": "active",
                "title": "Checklist",
            }
        )


def test_document_continue_rejects_a_noop_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions = PostgresConversationActions(sa.create_engine("sqlite://"))
    existing = _document_event(1, "DOCUMENT_TASK_STARTED", "actueel", "active")

    class Timeline:
        def events(self, _thread_id):  # type: ignore[no-untyped-def]
            return (existing,)

    monkeypatch.setattr(
        PostgresConversationActions,
        "_timeline",
        lambda _self, _turn: Timeline(),
    )
    turn = ConversationTurn.private(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message-new",
        "Ga hiermee door.",
        "2026-08-23T14:01:00Z",
    )
    content = str(existing.payload["data"]["content"])
    call = ConversationActionCall(
        "call-new",
        "checkpoint_document_task",
        {
            "content": content,
            "filename": "actueel.md",
            "mode": "continue_current",
            "status": "active",
            "title": "Werk actueel",
        },
    )

    with pytest.raises(Exception, match="geen aantoonbare voortgang"):
        actions._execute_document_task(turn, call)


def test_completed_document_rejects_empty_sections() -> None:
    with pytest.raises(Exception, match="lege sectie"):
        PostgresConversationActions._validate_completed_document(
            "# Handleiding\n\n## Doel\n\n## Verificatie\n"
        )


def test_completed_document_accepts_substantive_sections() -> None:
    PostgresConversationActions._validate_completed_document(
        "# Handleiding\n\n## Doel\nHerstel veilig vanaf het laatste bewijs.\n\n"
        "## Verificatie\nControleer de opgeslagen hash en voer één gerichte "
        "rooktest uit voordat de taak wordt gesloten.\n"
    )


def _completed_exploration() -> CompletedPersonalExploration:
    interest = PersonalInterestClaim(
        "tenant",
        "installation",
        "jaap",
        "conversation",
        "message",
        "personal-interest:income",
        "intent:personal-interest:income",
        "Slimme thuistemplates",
        "Ik wil zelf waarde maken.",
        "Welke template is bruikbaar?",
        "2026-08-23T13:00:00Z",
        8,
    )
    return CompletedPersonalExploration(
        interest, PersonalInterestExploration("Maak een planner.", "model"), 8
    )


def _personal_event(
    sequence: int, event_type: str, data: dict[str, object]
) -> TimelineEvent:
    return TimelineEvent(
        event_id=UUID(int=10_000 + sequence),
        thread_id="intent:personal-interest:income",
        sequence=sequence,
        checkpoint_id=f"intent:personal-interest:income:{sequence}",
        operation_id="personal-interest:income",
        event_type=event_type,
        payload={"data": data},  # type: ignore[arg-type]
        payload_sha256="0" * 64,
        occurred_at=NOW,
    )


def _personal_work_events(principal_id: str = "jaap") -> tuple[TimelineEvent, ...]:
    exploration_text = "Maak een planner."
    return (
        _personal_event(
            1,
            "PERSONAL_INTENT_ADOPTED",
            {
                "conversation_id": "conversation",
                "intent_id": "personal-interest:income",
                "motivation": "Ik wil zelf waarde maken.",
                "next_exploration": "Welke template is bruikbaar?",
                "principal_id": principal_id,
                "source_message_id": "message",
                "title": "Slimme thuistemplates",
            },
        ),
        _personal_event(
            2,
            "PERSONAL_EXPLORATION_COMPLETED",
            {
                "exploration_sha256": hashlib.sha256(
                    exploration_text.encode("utf-8")
                ).hexdigest(),
                "exploration_text": exploration_text,
                "provider": "model",
            },
        ),
    )


@pytest.mark.parametrize(
    ("store_type", "stage", "completed_type"),
    (
        (PostgresPersonalInterestStore, "exploration", CompletedPersonalExploration),
    ),
)
def test_personal_completed_work_uses_the_exact_shared_checkpoint_selection(
    store_type: type, stage: str, completed_type: type
) -> None:
    captured: dict[str, object] = {}
    events = _personal_work_events()

    class Timeline:
        def list_checkpoints(self, **kwargs):  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            return (SimpleNamespace(thread_id=events[0].thread_id, revision=8),)

        def load_with_events(self, thread_id):  # type: ignore[no-untyped-def]
            assert thread_id == events[0].thread_id
            return SimpleNamespace(thread_id=thread_id, revision=8), events

    class Actions:
        def _timeline_for(self, tenant_id, installation_id):  # type: ignore[no-untyped-def]
            assert (tenant_id, installation_id) == ("tenant", "installation")
            return Timeline()

    store = object.__new__(store_type)
    store._actions = Actions()
    completed = store.completed_unprojected(
        tenant_id="tenant", installation_id="installation", now=NOW
    )

    assert isinstance(completed, completed_type)
    assert completed.revision == 8
    assert captured["phases"] == (f"{stage}_completed",)
    assert captured["statuses"] == ("active",)
    assert captured["updated_before"] == NOW
    assert captured["limit"] == 1


@pytest.mark.parametrize(
    ("store_type", "stage", "source_method", "claim_type", "event_type"),
    (
        (
            PostgresPersonalInterestStore,
            "exploration",
            "_claim_from_events",
            PersonalInterestClaim,
            "PERSONAL_EXPLORATION_CLAIMED",
        ),
    ),
)
def test_personal_work_claim_stages_keep_their_exact_durable_contract(
    monkeypatch: pytest.MonkeyPatch,
    store_type: type,
    stage: str,
    source_method: str,
    claim_type: type,
    event_type: str,
) -> None:
    interest = _completed_exploration().claim
    source = interest
    state = SimpleNamespace(
        thread_id=interest.thread_id,
        operation_id=interest.intent_id,
        phase="ready",
        status="active",
        revision=8,
        retry_count=1,
        last_error_fingerprint="b" * 64,
        deadline=None,
    )
    captured: dict[str, object] = {}

    class Timeline:
        def list_checkpoints(self, **kwargs):  # type: ignore[no-untyped-def]
            captured["list"] = kwargs
            return (state,)

        def events(self, thread_id):  # type: ignore[no-untyped-def]
            return ()

        def transition(self, **kwargs):  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            return SimpleNamespace(revision=9)

    class Actions:
        def _timeline_for(self, tenant_id, installation_id):  # type: ignore[no-untyped-def]
            return Timeline()

    store = object.__new__(store_type)
    store._actions = Actions()
    store._lease_seconds = 90
    monkeypatch.setattr(store_type, source_method, staticmethod(lambda *args: source))

    claim = store.claim_next(
        tenant_id="tenant", installation_id="installation", now=NOW
    )

    assert isinstance(claim, claim_type)
    assert claim.revision == 9
    assert captured["checkpoint_id"] == f"{interest.thread_id}:{stage}:9"
    assert captured["operation_id"] == interest.intent_id
    assert captured["phase"] == f"{stage}_claimed"
    assert captured["event_type"] == event_type
    assert captured["retry_count"] == 1
    assert captured["last_error_fingerprint"] == "b" * 64
    assert captured["deadline"] == NOW + timedelta(seconds=90)
    assert captured["data"]["intent_id"] == interest.intent_id


@pytest.mark.parametrize(
    ("store_type", "stage", "source_method", "expired_marker", "error_text"),
    (
        (
            PostgresPersonalInterestStore,
            "exploration",
            "_claim_from_events",
            "lease-expired",
            "personal exploration lease expired",
        ),
    ),
)
def test_personal_work_claim_stages_recover_their_exact_expired_lease(
    monkeypatch: pytest.MonkeyPatch,
    store_type: type,
    stage: str,
    source_method: str,
    expired_marker: str,
    error_text: str,
) -> None:
    interest = _completed_exploration().claim
    source = interest
    waiting = SimpleNamespace(
        thread_id=interest.thread_id,
        operation_id=interest.intent_id,
        phase=f"{stage}_claimed",
        status="waiting_for_proof",
        revision=8,
        retry_count=0,
        last_error_fingerprint=None,
        deadline=NOW - timedelta(seconds=1),
    )
    recovered = SimpleNamespace(
        **{
            **waiting.__dict__,
            "status": "failed",
            "revision": 9,
            "retry_count": 1,
            "last_error_fingerprint": "c" * 64,
        }
    )
    captured: dict[str, object] = {}

    class Timeline:
        def list_checkpoints(self, **kwargs):  # type: ignore[no-untyped-def]
            return (waiting,)

        def events(self, thread_id):  # type: ignore[no-untyped-def]
            return ()

        def record_recovery_failure(self, **kwargs):  # type: ignore[no-untyped-def]
            captured["recovery"] = kwargs
            return recovered

        def transition(self, **kwargs):  # type: ignore[no-untyped-def]
            captured["transition"] = kwargs
            return SimpleNamespace(revision=10)

    class Actions:
        def _timeline_for(self, tenant_id, installation_id):  # type: ignore[no-untyped-def]
            return Timeline()

    store = object.__new__(store_type)
    store._actions = Actions()
    store._lease_seconds = 90
    monkeypatch.setattr(store_type, source_method, staticmethod(lambda *args: source))

    assert (
        store.claim_next(tenant_id="tenant", installation_id="installation", now=NOW)
        is not None
    )
    recovery = captured["recovery"]
    assert recovery["checkpoint_id"] == f"{interest.thread_id}:{expired_marker}:9"
    assert recovery["error_text"] == error_text
    transition = captured["transition"]
    assert transition["expected_revision"] == 9
    assert transition["checkpoint_id"] == f"{interest.thread_id}:{stage}:10"
    assert transition["retry_count"] == 1
    assert transition["last_error_fingerprint"] == "c" * 64


def test_personal_work_stages_keep_complete_projection_and_failure_contracts() -> None:
    exploration = _completed_exploration()
    interest = exploration.claim
    cases = (
        (
            PostgresPersonalInterestStore,
            interest,
            exploration.exploration,
            CompletedPersonalExploration,
            "exploration",
            "PERSONAL_EXPLORATION_COMPLETED",
            "exploration-projected",
            "PERSONAL_EXPLORATION_PROJECTED",
        ),
    )
    for (
        store_type,
        claim,
        artifact,
        completed_type,
        stage,
        completed_event,
        projected_checkpoint,
        projected_event,
    ) in cases:
        transitions: list[dict[str, object]] = []
        failures: list[dict[str, object]] = []

        class Timeline:
            def transition(self, **kwargs):  # type: ignore[no-untyped-def]
                transitions.append(kwargs)
                return SimpleNamespace(revision=kwargs["expected_revision"] + 1)

            def record_recovery_failure(self, **kwargs):  # type: ignore[no-untyped-def]
                failures.append(kwargs)

        class Actions:
            def _timeline_for(self, tenant_id, installation_id):  # type: ignore[no-untyped-def]
                assert tenant_id == interest.tenant_id
                assert installation_id == interest.installation_id
                return Timeline()

        store = object.__new__(store_type)
        store._actions = Actions()
        completed = store.complete(claim, artifact, now=NOW)
        assert isinstance(completed, completed_type)
        assert completed.revision == 9
        store.mark_projected(completed, now=NOW)
        store.record_failure(claim, RuntimeError("test failure"), now=NOW)

        assert transitions[0]["checkpoint_id"] == (
            f"{interest.thread_id}:{stage}-completed"
        )
        assert transitions[0]["event_type"] == completed_event
        assert transitions[0]["status"] == "active"
        assert transitions[0]["operation_id"] == interest.intent_id
        assert transitions[0]["data"]["intent_id"] == interest.intent_id
        assert transitions[1]["checkpoint_id"] == (
            f"{interest.thread_id}:{projected_checkpoint}"
        )
        assert transitions[1]["event_type"] == projected_event
        assert transitions[1]["status"] == "completed"
        assert transitions[1]["expected_revision"] == 9
        assert failures[0]["checkpoint_id"] == (
            f"{interest.thread_id}:{stage}-failed:9"
        )
        assert failures[0]["expected_revision"] == 8
        assert failures[0]["operation_id"] == interest.intent_id
        assert failures[0]["error_text"] == "RuntimeError: test failure"


def test_retry_claim_preserves_error_fingerprint_until_third_identical_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fingerprint = "a" * 64
    state = SimpleNamespace(
        thread_id="intent:personal-interest:income",
        operation_id="personal-interest:income",
        phase="exploration_claimed",
        status="failed",
        revision=8,
        retry_count=2,
        last_error_fingerprint=fingerprint,
        deadline=None,
    )
    captured = {}

    class Timeline:
        def list_checkpoints(self, **kwargs):  # type: ignore[no-untyped-def]
            return (state,)

        def events(self, thread_id):  # type: ignore[no-untyped-def]
            return ()

        def transition(self, **kwargs):  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            return SimpleNamespace(revision=9)

    class Actions:
        def _timeline_for(self, tenant_id, installation_id):  # type: ignore[no-untyped-def]
            return Timeline()

    store = object.__new__(PostgresPersonalInterestStore)
    store._actions = Actions()  # type: ignore[attr-defined]
    store._lease_seconds = 90  # type: ignore[attr-defined]
    monkeypatch.setattr(
        PostgresPersonalInterestStore,
        "_claim_from_events",
        staticmethod(lambda *args: _completed_exploration().claim),
    )

    claim = store.claim_next(
        tenant_id="tenant", installation_id="installation", now=NOW
    )

    assert claim is not None
    assert captured["retry_count"] == 2
    assert captured["last_error_fingerprint"] == fingerprint
    assert captured["deadline"] == NOW + timedelta(seconds=90)


@pytest.mark.parametrize("step_index", [-1, True, 1.5, "1"])
def test_external_step_rejects_invalid_index_before_access(step_index) -> None:
    tools = PostgresExternalConversationTools(
        sa.create_engine("sqlite://"),
        SimpleNamespace(action_names=("inspect_item",)),
        object(),
    )
    turn = ConversationTurn.private(
        "tenant", "installation", "jaap", "conversation", "message", "test",
        "2026-09-08T09:00:00Z",
    )
    with pytest.raises(ValueError, match="step index"):
        tools.pending(turn, step_index=step_index)
    with pytest.raises(ValueError, match="step index"):
        tools.execute(
            turn, ConversationActionCall("call", "inspect_item", {}),
            step_index=step_index,
        )


def test_external_step_slots_are_shared_across_tools_but_isolated_by_owner() -> None:
    turn = ConversationTurn.private(
        "tenant", "installation", "jaap", "conversation", "message", "test",
        "2026-09-08T09:00:00Z",
    )
    thread_id = PostgresExternalConversationTools._thread_id
    first = thread_id(turn, "inspect_item", 1)
    assert first == thread_id(turn, "different_provider_tool", 1)
    assert first != thread_id(turn, "inspect_item", 2)
    assert first != thread_id(replace(turn, conversation_id="other"), "inspect_item", 1)
    other_person = ConversationTurn.private(
        "tenant", "installation", "someone_else", "conversation", "message", "test",
        "2026-09-08T09:00:00Z",
    )
    assert first != thread_id(other_person, "inspect_item", 1)
    assert first != thread_id(replace(turn, tenant_id="other"), "inspect_item", 1)
    assert first != thread_id(replace(turn, installation_id="other"), "inspect_item", 1)


@pytest.mark.parametrize(("handler", "finished"), [
    ("file_batch", "FILE_BATCH_COMPLETED"),
    ("validated_file_edit", "VALIDATED_FILE_EDIT_ROLLED_BACK"),
    ("repository_improvement", "REPOSITORY_IMPROVEMENT_COMMITTED"),
    ("research", "SOURCE_READY"),
])
def test_native_pending_resumes_only_incomplete_thread_and_reads_fresh_receipt(
    monkeypatch, handler, finished,
):
    from unittest.mock import Mock
    from eva.application.task_runtime import engine

    assert engine().ACTIONS_VERSION == 2
    actions = PostgresConversationActions(sa.create_engine("sqlite://"))
    turn = ConversationTurn.private("tenant", "home", "owner", "dashboard:demo", "item",
                                    "Controleer de taak.", "2026-08-29T14:25:00Z")
    thread = getattr(actions, f"_{handler}_thread_id")(turn)
    timeline = Mock()
    timeline.existing_threads.return_value = frozenset({thread})
    timeline.load.side_effect = [SimpleNamespace(status="active"), SimpleNamespace(status="completed")]
    started = (SimpleNamespace(event_type="STARTED"),)
    completed = (*started, SimpleNamespace(event_type=finished))
    timeline.events.side_effect = [started, completed, completed]
    resume = Mock()
    receipt = Mock(return_value=object())
    monkeypatch.setattr(actions, "_timeline", lambda _: timeline)
    monkeypatch.setattr(actions, f"_resume_{handler}", resume)
    monkeypatch.setattr(actions, f"_{handler}_receipt", receipt)
    assert actions.pending(turn) is receipt.return_value
    receipt.assert_called_once_with(turn, completed)
    assert actions.pending(turn) is receipt.return_value
    resume.assert_called_once_with(turn, started)
    assert timeline.events.call_count == 3
    assert all(call.args == (thread,) for call in timeline.events.call_args_list)


def test_native_nested_action_scope_never_exposes_half_a_provider():
    from eva.adapters.postgres.conversation_actions import isolated_conversation_tools
    from eva.application.conversation import ConversationConflict

    class Tools:
        action_names = ("lookup", "confirm")
        supports_indexed_steps = True

        def execute(self, *_args, **_kwargs):
            pytest.fail("unavailable tool executed")

        def pending(self, *_args, **_kwargs):
            pytest.fail("unavailable tool queried")

    actions = PostgresConversationActions(sa.create_engine("sqlite://"), external_tools=(Tools(),))
    turn = ConversationTurn.private("tenant", "home", "owner", "dashboard:demo", "scope",
                                    "Zoek iets op.", "2026-08-29T14:25:00Z")
    with isolated_conversation_tools("lookup", "confirm"):
        assert actions.continuation_action_names(turn) == Tools.action_names
        with isolated_conversation_tools("lookup"):
            assert actions.available_action_names(turn) == ()
            assert actions.pending(turn) is None
            with pytest.raises(ConversationConflict):
                actions.execute_step(turn, ConversationActionCall("id", "lookup", {}), step_index=1)
        assert actions.available_action_names(turn) == Tools.action_names


def test_household_indexed_step_checks_each_provider_once_and_rechecks_revocation():
    from unittest.mock import Mock
    from eva.application.conversation import ConversationConflict

    turn = Mock(audience=SimpleNamespace(kind="household"), conversation_id="home", observation_binding=None)
    call = ConversationActionCall("id", "lookup", {})
    provider = Mock(action_names=("lookup", "edit"), supports_indexed_steps=True,
                               available_action_names=Mock(side_effect=[("lookup",), ()]), execute=Mock())
    actions = PostgresConversationActions(sa.create_engine("sqlite://"), external_tools=(provider,))
    assert actions.execute_step(turn, call, step_index=1) is provider.execute.return_value
    with pytest.raises(ConversationConflict, match="unavailable"):
        actions.execute_step(turn, call, step_index=2)
    assert provider.available_action_names.call_count == 2
    provider.execute.assert_called_once_with(turn, call, step_index=1)


def test_native_command_and_reuse_require_one_registered_provider():
    from unittest.mock import Mock
    from eva.adapters.postgres.conversation_actions import isolated_conversation_tools

    turn = ConversationTurn.private("tenant", "home", "owner", "dashboard:demo", "id", "test", "2026-08-29T14:25:00Z")
    call = ConversationActionCall("id", "lookup", {})
    other = ConversationActionCall("two", "search", {})
    first = Mock(action_names=("lookup", "confirm"), explicit_action=Mock(return_value=call),
                            reuse_verified_action=Mock(return_value=None))
    second = Mock(action_names=("search",), explicit_action=Mock(return_value=other),
                             reuse_verified_action=Mock())
    actions = PostgresConversationActions(sa.create_engine("sqlite://"), external_tools=(first, second))
    assert actions.select_explicit_command(turn, first.action_names) is call
    first.explicit_action.assert_called_once_with(turn)
    assert actions.select_explicit_command(turn, actions.action_names) is None
    first.explicit_action.return_value = other
    second.explicit_action.return_value = None
    assert actions.select_explicit_command(turn, actions.action_names) is None
    assert actions.reuse_verified_action(turn) is second.reuse_verified_action.return_value
    with isolated_conversation_tools("search"):
        assert actions.reuse_verified_action(turn) is None
    first.reuse_verified_action.assert_called_once_with(turn)
    second.reuse_verified_action.assert_called_once_with(turn)


def test_interest_projection_checks_owner_before_results_and_uses_latest_proof():
    from eva.application.task_runtime import engine

    def event(kind, **fields):
        return SimpleNamespace(event_type="PERSONAL_" + kind, data=fields)

    def adopted(owner, **extra):
        return event("INTENT_ADOPTED", principal_id=owner, title="Lamp",
                     motivation="Licht", next_exploration="Ontwerp", **extra)

    rows = {
        "foreign": [adopted("other"), event("PRODUCT_RELEASE_COMPLETED")],
        "managed": [adopted("me", origin="eva_initiative")],
        "own": [adopted("me"), adopted("other"),
                event("EXPLORATION_COMPLETED", exploration_text="verouderd"),
                event("EXPLORATION_COMPLETED", exploration_text="nieuw"),
                event("PROTOTYPE_COMPLETED", title="Test", filename="test.md", content_sha256="hash"),
                event("PRODUCT_RELEASE_COMPLETED", filename="lamp.zip", content_sha256="sha", price_eur_cents=375)],
    }
    host = SimpleNamespace(available_action_names=lambda turn: ("list_own_initiatives",), _event_data=lambda row: row.data)
    states = [SimpleNamespace(thread_id=key, status="completed") for key in (*rows, "outside-limit")]
    args = host, SimpleNamespace(principal_id="me"), SimpleNamespace(interest_events=lambda states: rows), states, 1
    summary, = engine().action_interests(*args)
    assert "nieuw" in summary and "verouderd" not in summary
    assert "test.md" in summary and "lamp.zip" in summary
    assert "€3.75. Nog zonder publicatie, betaling of omzet." in summary
    rows["own"][-1].data.pop("filename")
    with pytest.raises(ConversationConflict, match="product release"):
        engine().action_interests(*args)
