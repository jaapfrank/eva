"""Exercise native channel, replay and authority boundaries."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application.cancellation import (
    CancellationSignal,
    WorkInterrupted,
    cancellation_scope,
)
from eva.application.conversation import (
    ConversationConflict,
    ConversationExecutionLimitReached,
    ConversationModelUsage,
    ConversationStopped,
    ConversationTurn,
    GroundedReply,
    RecentConversationMessage,
)
from eva.bootstrap import dialogue_runtime
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime

TURN = ConversationTurn.private("tenant", "fixture", "owner", "telegram:101", "request",
                                "Vertel verder", "2026-12-18T10:00:20Z")
USAGE = ConversationModelUsage.measured(input_tokens=42, output_tokens=7, tool_calls=1)
DURABLE = ConversationModelUsage.measured(input_tokens=61, output_tokens=9, tool_calls=2)
ANSWER = GroundedReply(TURN.conversation_id, TURN.message_id, "Voorbeeld.", (),
                       TURN.occurred_at, "fixture", USAGE)


@pytest.fixture
def case(monkeypatch):
    assert dialogue_runtime.backend.__name__ == "eva_dialogue_rs"
    runtime = Mock()
    journal = runtime._journal.return_value
    journal.execution.return_value = nullcontext()
    journal.committed_reply.return_value = None
    journal.commit_reply.side_effect = lambda _, reply: reply
    journal.recent.return_value = ()
    journal.model_usage.return_value = ConversationModelUsage.unmeasured()
    model = runtime._conversation.respond
    model.return_value = ANSWER
    for target in ("private_continuity.with_private_continuity", "family_life.with_family_context",
                   "household_continuity.with_household_continuity"):
        monkeypatch.setattr("eva.bootstrap." + target, lambda host, turn, recent: recent)
    return SimpleNamespace(
        runtime=runtime, journal=journal, model=model,
        run=lambda turn=TURN, recent=(): PostgresHindsightMemoryRuntime._respond_admitted(
            runtime, turn, recent),
    )


@pytest.mark.parametrize("channel", ["telegram:101", "other"])
def test_stable_merge_then_keep_only_last_twelve(case, channel):
    def row(source, second):
        return RecentConversationMessage("user", f"{source} {second}", f"2026-12-18T10:00:{second:02d}Z")

    turn = replace(TURN, conversation_id=channel)
    incoming = tuple(row("incoming", second) for second in (15, 6, 8))
    stored = tuple(row("saved", second) for second in range(12))
    case.journal.recent.return_value = stored
    assert case.run(turn, incoming) == ANSWER
    case.journal.recent.assert_called_once_with(turn, exclude_message_id=turn.message_id)
    expected = (*stored[3:7], incoming[1], *stored[7:9], incoming[2], *stored[9:], incoming[0])
    assert case.model.call_args.args[1] == (expected if channel.startswith("telegram:") else stored)
    case.journal.ensure_running.assert_called_once_with(turn)


def test_replay_precedes_stop_and_context(case):
    turn = replace(TURN, text="/stop")
    case.journal.committed_reply.return_value = ANSWER
    assert case.run(turn) is ANSWER
    case.journal.request_conversation_stop.assert_not_called()
    case.journal.admit.assert_called_once_with(turn)
    case.journal.recent.assert_not_called()
    case.model.assert_not_called()
    case.journal.commit_reply.assert_not_called()


def test_explicit_stop_commits_once_without_model(case):
    case.journal.request_conversation_stop.return_value = 1
    assert case.run(replace(TURN, text="/stop")).provider == "runtime:conversation-stop-command"
    case.journal.commit_reply.assert_called_once()
    case.model.assert_not_called()


@pytest.mark.parametrize("error", [ConversationStopped, ConversationExecutionLimitReached, WorkInterrupted])
@pytest.mark.parametrize("measured", [False, True])
def test_interrupt_retains_usage_and_commits_once(case, error, measured):
    case.journal.ensure_running.side_effect = error("halt")
    if measured:
        case.journal.model_usage.return_value = DURABLE
    reply = case.run()
    limited = error is ConversationExecutionLimitReached
    assert reply.provider == ("runtime:conversation-limit" if limited else "runtime:conversation-stop")
    expected = DURABLE if measured else (ConversationModelUsage.unmeasured() if limited else USAGE)
    assert reply.model_usage == expected
    case.journal.commit_reply.assert_called_once_with(TURN, reply)


def test_initiative_and_early_cancellation_precede_journal(case):
    with pytest.raises(ConversationConflict):
        case.run(replace(TURN, conversation_id="initiative-task:untrusted"))
    signal = CancellationSignal()
    signal.cancel()
    with cancellation_scope(signal), pytest.raises(WorkInterrupted):
        case.run()
    case.runtime._journal.assert_not_called()


def test_cancel_after_model_starts_is_checked_before_authority_and_commit(case):
    signal = CancellationSignal()

    def model(turn, recent, *, before_step, model_journal):
        assert model_journal is case.journal
        signal.cancel()
        before_step(turn, USAGE)
        pytest.fail("continued after cancellation")

    case.model.side_effect = model
    with cancellation_scope(signal):
        reply = case.run()
    assert reply.provider == "runtime:conversation-stop" and reply.model_usage == USAGE
    case.runtime.admit_turn_audience.assert_called_once_with(TURN)
    case.journal.ensure_running.assert_not_called()


def test_revocation_in_callback_exits_both_contexts_without_retry(case, monkeypatch):
    events = []

    @contextmanager
    def scope(name):
        events.append(name)
        try:
            yield
        except PermissionError:
            events.append("exit " + name)
            raise

    monkeypatch.setattr("eva.bootstrap.codex_work.codex_scope", lambda _: scope("codex"))
    case.journal.execution.side_effect = lambda _: scope("journal")
    case.runtime.admit_turn_audience.side_effect = (None, PermissionError("revoked"))

    def model(turn, recent, *, before_step, model_journal):
        before_step(turn, USAGE)
        pytest.fail("continued after revocation")

    case.model.side_effect = model
    with pytest.raises(PermissionError, match="revoked"):
        case.run()
    assert events == ["journal", "codex", "exit codex", "exit journal"]
    case.journal.commit_reply.assert_not_called()
    case.journal.ensure_running.assert_not_called()
    case.model.assert_called_once()


def test_final_commit_failure_cannot_restart_a_turn(case):
    case.journal.commit_reply.side_effect = ConversationStopped("late stop")
    with pytest.raises(ConversationStopped, match="late stop"):
        case.run()
    case.model.assert_called_once()
    case.journal.commit_reply.assert_called_once()


def test_no_fallback_on_internal_import_error(monkeypatch):
    def broken(name):
        raise ModuleNotFoundError(name="broken_dependency")

    from eva.application import task_runtime
    monkeypatch.setattr(task_runtime, "import_module", broken)
    with pytest.raises(ModuleNotFoundError):
        task_runtime.engine.__wrapped__()


@pytest.fixture(params=["household", "telegram_group"])
def shared(case, request):
    from eva.application.memory_audience import (
        HouseholdConsentReference,
        MemoryAudience,
        TelegramGroupConsentReference,
    )

    if request.param == "household":
        ref = HouseholdConsentReference(TURN.principal_id, "fixture", "household-consent:first")
        audience = MemoryAudience.household(principal_id=TURN.principal_id, household_id="fixture", consent_ref=ref)
        channel = "household:fixture:conversation:room"
        field = "_household_consent"
    else:
        ref = TelegramGroupConsentReference(TURN.principal_id, "-1234", "telegram-group-consent:first")
        audience = MemoryAudience.telegram_group(principal_id=TURN.principal_id, group_chat_id="-1234", consent_ref=ref)
        channel = "telegram:-1234"
        field = "_group_consent"

    host = case.runtime
    case.turn = replace(TURN, audience=audience, conversation_id=channel, message_id=channel + ":11")
    case.field = field
    case.ref = ref
    case.authority = getattr(host, field).active_reference
    case.authority.return_value = ref
    host.admit_turn_audience.side_effect = lambda t: PostgresHindsightMemoryRuntime.admit_turn_audience(host, t)
    return case


def test_exact_scope_voice_admission_and_clock(shared):
    from datetime import UTC

    case = shared
    turn = case.turn
    first = replace(turn, occurred_at="2026-12-18T10:00:19Z")
    case.journal.admit_voice_ingress.return_value = first
    assert PostgresHindsightMemoryRuntime.admit_voice_turn(case.runtime, turn) is first
    case.runtime._require_runtime_scope.assert_called_once_with(turn.tenant_id, turn.installation_id)
    args = case.authority.call_args.kwargs
    assert args["principal_id"] == turn.principal_id
    key = "household_id" if turn.audience.kind == "household" else "group_chat_id"
    assert args[key] == getattr(turn.audience, key)
    assert args["now"].tzinfo == UTC and args["now"].microsecond == 0
    case.journal.admit_voice_ingress.assert_called_once_with(turn)


@pytest.mark.parametrize("reason", ["missing", "unknown", "changed", "error", "scope", "cancelled"])
def test_failed_shared_admission_cannot_open_journal(shared, reason):
    case = shared
    signal = CancellationSignal()
    cause = RuntimeError("internal detail")
    if reason == "missing":
        setattr(case.runtime, case.field, None)
    if reason == "unknown":
        case.authority.return_value = None
    if reason == "changed":
        case.authority.return_value = replace(case.ref, operation_id=case.ref.operation_id + "-reissued")
    if reason == "error":
        case.authority.side_effect = cause
    if reason == "scope":
        case.runtime._require_runtime_scope.side_effect = ValueError("wrong installation")
    if reason == "cancelled":
        signal.cancel()
    with cancellation_scope(signal), pytest.raises(WorkInterrupted if reason == "cancelled" else ValueError) as raised:
        PostgresHindsightMemoryRuntime.admit_voice_turn(case.runtime, case.turn)
    if reason == "error":
        assert raised.value.__cause__ is cause
        assert "internal detail" not in str(raised.value)
    if reason in ("cancelled", "scope"):
        case.authority.assert_not_called()
    case.runtime._journal.assert_not_called()


def test_recheck_shared_grant_after_model_before_commit(shared):
    shared.authority.side_effect = [shared.ref, None]
    with pytest.raises(ValueError, match="not active and exact"):
        shared.run(shared.turn)
    shared.model.assert_called_once()
    shared.journal.ensure_running.assert_not_called()
    shared.journal.commit_reply.assert_not_called()
    assert shared.authority.call_count == 2


@pytest.mark.parametrize("result", ["recovered", "unrecovered", "interrupt", "initiative"])
def test_repair_stays_in_foreground_without_retry(case, monkeypatch, result):
    events = []
    error = KeyboardInterrupt() if result == "interrupt" else RuntimeError("synthetic failure")

    @contextmanager
    def foreground():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    def fail(turn, recent):
        events.append("admitted")
        raise error

    def repair(runtime, turn, received):
        assert received is error and received.__traceback__ is not None
        events.append("repair")
        return ANSWER if result == "recovered" else None

    monkeypatch.setattr("eva.bootstrap.self_repair.repair_failed_turn", repair)
    case.runtime._cold_path.foreground.side_effect = foreground
    case.runtime._respond_admitted.side_effect = fail
    if result == "initiative":
        monkeypatch.setattr("eva.application.initiative_execution.current_initiative", lambda: object())
    if result == "recovered":
        assert PostgresHindsightMemoryRuntime.respond(case.runtime, TURN) is ANSWER
    else:
        with pytest.raises(type(error)) as raised:
            PostgresHindsightMemoryRuntime.respond(case.runtime, TURN)
        assert raised.value is error
    if result == "initiative":
        assert events == ["admitted"]
    elif result == "interrupt":
        assert events == ["enter", "admitted", "exit"]
    else:
        assert events == ["enter", "admitted", "repair", "exit"]


@pytest.mark.parametrize("error_type", [ConversationStopped, WorkInterrupted, ConversationExecutionLimitReached])
def test_local_dashboard_final_commit_cannot_be_retried_as_stop_or_limit(case, error_type):
    turn = replace(TURN, conversation_id="dashboard:fixture", text="Hoeveel is 12 plus 5?")
    failure = error_type("during write")
    case.journal.commit_reply.side_effect = failure
    with pytest.raises(error_type) as raised:
        case.run(turn)
    assert raised.value is failure
    case.model.assert_not_called()
    case.journal.ensure_running.assert_called_once_with(turn)
    case.journal.commit_reply.assert_called_once()
    assert case.journal.commit_reply.call_args.args[1].provider == "core:public-computation"
    case.journal.model_usage.assert_called_once_with(turn)


@pytest.mark.parametrize("text", ["Hoeveel is 12 plus 5?", "Welke datum is het over twee weken?"])
def test_local_route_does_not_replace_a_previous_attempt(case, text):
    turn = replace(TURN, conversation_id="dashboard:fixture", text=text)
    case.journal.model_usage.return_value = DURABLE
    assert case.run(turn) == ANSWER
    case.model.assert_called_once()


@pytest.mark.parametrize("text,local", [
    ("Wat is 21 plus 9?", True),
    ("Wat is 21 plus 9? En hoe warm is het in huis?", False),
    ("Hoe warm is het in de woonkamer?", False),
])
def test_admitted_household_device_can_only_compute_numbers(case, text, local):
    from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
    actor = "household-device:fixture"
    audience = MemoryAudience.household(
        principal_id=actor, household_id="house",
        consent_ref=HouseholdConsentReference(actor, "house", "household-consent:test"),
    )
    turn = replace(TURN, conversation_id="household:house:conversation:sample",
                   message_id="household:house:conversation:sample:request",
                   audience=audience, principal_id=actor, text=text)
    reply = case.run(turn)
    assert case.model.called is not local
    if local:
        assert reply.text == "Dat is 30."
        case.journal.ensure_running.assert_called_once_with(turn)
    case.journal.commit_reply.assert_called_once_with(turn, reply)


def test_mocked_postgres_journal_retains_separate_admission_and_replay(case):
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal

    journal = Mock(spec=PostgresConversationJournal)
    journal.execution.return_value = nullcontext()
    journal.committed_reply.return_value = ANSWER
    case.runtime._journal.return_value = journal
    assert case.run() == ANSWER
    journal.admit.assert_called_once_with(TURN)
    journal.committed_reply.assert_called_once_with(TURN)
    journal.admit_or_replay.assert_not_called()
    case.model.assert_not_called()


def test_postgres_replay_uses_one_checked_snapshot_and_rejects_changed_ingress(case, monkeypatch):
    from uuid import uuid4
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.adapters.postgres.operational_timeline import CheckpointConflict, TimelineScope

    engine = SimpleNamespace(url=SimpleNamespace(get_backend_name=lambda: "postgresql"))
    journal = PostgresConversationJournal(engine, TimelineScope(uuid4(), uuid4()))
    monkeypatch.setattr(journal, "execution", lambda turn: nullcontext())
    case.runtime._journal.return_value = journal
    timeline = journal._timeline = Mock()
    assert journal.admit_or_replay(TURN) is None
    timeline.load_with_events.assert_not_called()

    # Even a repeated stop command first resolves its original durable reply.
    turn = replace(TURN, text="/stop")
    ingress = SimpleNamespace(event_type="INGRESS_COMMITTED", occurred_at=journal._timestamp(turn.occurred_at),
                              payload={"data": journal._ingress_data(turn)})
    reply = SimpleNamespace(event_type="REPLY_COMMITTED", occurred_at=journal._timestamp(ANSWER.generated_at),
                            payload={"data": journal._reply_data(turn, ANSWER)})
    timeline.create_thread.side_effect = CheckpointConflict
    timeline.load_with_events.return_value = (Mock(), (ingress, reply))
    assert case.run(turn) == ANSWER
    timeline.load_with_events.assert_called_once_with(journal._thread_id(turn))
    with pytest.raises(ConversationConflict, match="different ingress"):
        case.run(TURN)
    assert journal.commit_reply(turn, ANSWER) == ANSWER
    with pytest.raises(ConversationConflict, match="different reply"):
        journal.commit_reply(turn, replace(ANSWER, text="Anders."))
    timeline.events.assert_not_called()
    timeline.load.assert_not_called()
    timeline.transition.assert_not_called()
    case.model.assert_not_called()
