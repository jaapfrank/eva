"""Native delegation boundaries use current grants, source and per-request budget."""
from types import SimpleNamespace as NS

import pytest

from eva.application.background_execution import (
    BackgroundExecutionScope, authorize_background_dispatch, background_execution,
    background_execution_namespace, background_model_output_limit, background_model_time_limit,
)
from eva.application.conversation import ConversationConflict, ConversationModelUsage, ConversationTurn
from eva.bootstrap.delegated_digital_runner import _DigitalBudgetExceeded, _TaskMemory, BackgroundConnectorActions
from eva.application.task_runtime import engine


def source():
    return ConversationTurn.private("tenant", "installation", "owner", "chat", "msg",
                                    "Original", "2026-10-12T10:00:00Z")


def test_bound_memory_query_keeps_one_exact_task_and_rejects_another_subject():
    turn = source()
    task = "Compare the documents"
    memory = _TaskMemory(None, turn, task, ({"instruction": "Limit to three findings."},))
    query = NS(tenant_id=turn.tenant_id, installation_id=turn.installation_id,
        principal_id=turn.principal_id, audience=turn.audience, conversation_id=turn.conversation_id,
        project_id=turn.project_id, subject_ids=(turn.principal_id,), scope=memory._scope,
        query_text=turn.text, query_purpose="conversation_reply")
    with background_execution(BackgroundExecutionScope(turn, "work:1", independent_task=task)):
        text = engine().delegation_query(memory, query)
        assert text.count(task) == 1 and turn.text not in text
        assert text.endswith("Limit to three findings.")
        query.subject_ids = ("another",)
        with pytest.raises(ConversationConflict, match="memory query"):
            engine().delegation_query(memory, query)


def test_scope_rechecks_dynamic_limits_and_authority_even_if_namespace_is_cached():
    turn = source()
    observations = []
    output = iter((27, 8, False))
    times = iter((9, 0.01, float("nan")))
    scope = BackgroundExecutionScope(turn, "work:1", observations.append,
        lambda _: next(output), lambda _: next(times))
    with background_execution(scope):
        assert background_execution_namespace(turn) == scope.namespace
        for expected, wall in ((27, 9.0), (8, 0.01)):
            authorize_background_dispatch(turn)
            assert background_model_output_limit(turn) == expected
            assert background_model_time_limit(turn) == wall
        with pytest.raises(ConversationConflict, match="output"):
            background_model_output_limit(turn)
        with pytest.raises(ConversationConflict, match="time"):
            background_model_time_limit(turn)
    assert observations == [turn, turn]
    assert background_execution_namespace(turn) is None


def test_recovery_high_water_mark_is_exact_and_does_not_reload_prior_actions():
    invocations = []

    def slots():
        invocations.append(1)
        return ((15, "tool", "first"), (4, "tool", "second"), (15, "other", "third"))

    actions = BackgroundConnectorActions((), (), lambda _: None, 10, recorded_action_slots=slots)
    assert [actions._physical_step(i)[0] for i in range(6)] == [15, 4, 15, 16, 17, 18]
    assert invocations == [1]
    with pytest.raises(ConversationConflict, match="action index"):
        actions._physical_step(True)


def test_last_measured_response_may_finish_at_the_input_bound_without_renewal():
    grant = NS(maximum_model_runs=2, maximum_input_tokens=20, maximum_output_tokens=10)
    actual = ConversationModelUsage.measured(model_attempts=1, input_tokens=20, output_tokens=2, tool_calls=0)
    assert engine().delegation_limits(grant, actual, False) is None
    with pytest.raises(_DigitalBudgetExceeded, match="input budget"):
        engine().delegation_limits(grant, actual, True)


def test_recovery_and_delivery_cannot_borrow_each_others_authority():
    from eva.adapters.postgres.delegated_work import DelegatedWorkConflict

    # Reject ambiguous combinations even before reading a saved work item.
    for execution, request, binding in (("x", object(), None), ("x", None, "d"),
                                        (None, object(), "d"), ("x", object(), "d")):
        with pytest.raises(DelegatedWorkConflict, match="cannot be combined"):
            engine().delegation_access(None, None, None, None, execution, request, binding, False)


def test_research_command_rechecks_owner_after_preparation_and_limits_utf8_bytes(monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime
    from unittest.mock import Mock, create_autospec
    from uuid import UUID

    from eva.adapters.postgres.delegated_work import DelegatedWorkConflict, PostgresDelegatedWorkStore
    from eva.bootstrap.delegated_work_commands import DelegatedWorkConversationCommands
    from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService

    binding = UUID(int=1)
    service = DelegatedWorkOwnerService(
        create_autospec(PostgresDelegatedWorkStore, instance=True),
        owner_principal_id=UUID(int=2), principal_binding_id=binding,
        clock=lambda: datetime(2026, 10, 12, tzinfo=UTC),
    )
    available = Mock(return_value=True)
    execute = Mock(return_value={})
    monkeypatch.setattr(service, "available_for", available)
    monkeypatch.setattr(service, "command_key", lambda turn: turn.message_id)
    monkeypatch.setattr(service, "execute", execute)
    commands = DelegatedWorkConversationCommands(service=service)
    for count in (4097, 4096):
        turn = ConversationTurn.private("tenant", "installation", "owner", "chat", "msg",
                                       "Vraag onderzoeker om " + "é" * count, "2026-10-12T10:00:00Z")
        available.reset_mock()
        assert commands.handle(turn, principal_binding_id=UUID(int=3)) is None
        available.assert_not_called()
        prepared = commands.prepare(turn, principal_binding_id=binding)
        available.assert_called_once_with(turn)
        assert prepared is not None
        execute.assert_not_called()
        available.reset_mock()
        answer = prepared()
        available.assert_called_once_with(turn)
        assert answer is not None
        assert ("te lang" if count == 4097 else "ingepland") in answer.text
        if count == 4097:
            execute.assert_not_called()
        else:
            execute.assert_called_once_with("start", turn, request_key="msg", task="é" * 4096)

    execute.reset_mock()
    pending = commands.prepare(replace(source(), text="Vraag onderzoeker om een vergelijking"),
                               principal_binding_id=binding)
    assert pending is not None
    available.return_value = False
    with pytest.raises(DelegatedWorkConflict):
        pending()
    execute.assert_not_called()
