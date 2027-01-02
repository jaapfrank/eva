"""Exercise the native owner, guest, Telegram and outbox routes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.application.telegram_ingress import TelegramPrincipalBinding, TelegramPrincipalBindings
from eva.bootstrap import dialogue_runtime
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime as Runtime


@pytest.fixture
def runtime():
    assert dialogue_runtime.backend.CHANNEL_VERSION == 1
    host = Mock()
    host._runtime_tenant_id = "tenant"
    host._runtime_installation_id = "fixture"
    host._dashboard_owner_principal_id = UUID(int=1)
    host._dashboard_principal_binding_id = UUID(int=2)
    host._voice_identity = None
    host._conversation_actions = None
    host._telegram_principal_bindings_loader = None
    host._journal.return_value.committed_reply.return_value = None
    host._cold_path.submit.return_value = None
    return host


def test_guest_isolation(runtime):
    one, two = [Runtime.build_shared_room_turn(runtime, "  hallo ") for _ in range(2)]
    assert one.conversation_id != two.conversation_id
    assert one.principal_id == "guest-room-visitor"
    assert one.text == "hallo"
    Runtime.after_response(runtime, one, Mock())
    runtime._cold_path.submit.assert_not_called()
    runtime._journal.assert_not_called()


@pytest.mark.parametrize(
    "member, principal, thread",
    [
        (
            "..Andere Naam !!",
            "household-member:andere-naam",
            "household:member:andere-naam",
        ),
        ("__!", "household-member:member", "household:member:member"),
        ("A" * 32, "household-member:" + "a" * 32, "household:member:" + "a" * 32),
        (str(UUID(int=999)).upper(), str(UUID(int=999)), f"voice:room:{UUID(int=999)}"),
    ],
)
def test_room_member_scope(runtime, member, principal, thread):
    turn = Runtime.build_shared_room_turn(
        runtime, "Hoi", audience_mode="household_member", member_id=member
    )
    assert (turn.principal_id, turn.conversation_id) == (principal, thread)


def test_owner_scope_and_erasure(runtime):
    turn, reply = Runtime.dashboard_turn(runtime, "é" * 2048)
    runtime.respond.assert_called_once_with(turn)
    assert reply is runtime.respond.return_value
    assert turn.principal_id == str(UUID(int=1))
    assert turn.conversation_id == f"dashboard:{UUID(int=2)}"
    with pytest.raises(ValueError):
        Runtime.dashboard_turn(runtime, "é" * 2048 + " ")
    with pytest.raises(ValueError):
        Runtime.dashboard_erase_conversation_message(
            runtime, "guest:" + str(UUID(int=5))
        )
    runtime._cold_path.erase_document.assert_not_called()
    Runtime.dashboard_erase_conversation_message(runtime, turn.message_id)
    kwargs = runtime._cold_path.erase_document.call_args.kwargs
    assert kwargs["document_id"] == f"{turn.conversation_id}:exchange:{turn.message_id}"
    assert kwargs["principal_id"] == turn.principal_id
    runtime._dashboard_principal_binding_id = None
    with pytest.raises(RuntimeError):
        Runtime.dashboard_turn(runtime, "hallo")
    runtime.respond.assert_called_once()


def test_revoked_authority_blocks_telegram_replay_and_turn_stop(runtime):
    turn, _ = Runtime.dashboard_turn(runtime, "werk")
    runtime._delegated_work_commands.validate_authority.side_effect = PermissionError
    with pytest.raises(PermissionError):
        Runtime.respond_telegram_delegated_work(
            runtime, turn, telegram_user_id=42, chat_id="42"
        )
    runtime.admit_turn_audience.side_effect = PermissionError
    with pytest.raises(PermissionError):
        Runtime.request_turn_stop(runtime, turn)
    runtime._journal.assert_not_called()


def test_telegram_voice_confirmation_is_not_replayed(runtime):
    runtime._voice_identity = Mock()
    journal = runtime._journal.return_value
    turn, _ = Runtime.dashboard_turn(runtime, "/STEM ja A1B2C3D4E5")
    first = Runtime.respond_telegram_delegated_work(
        runtime, turn, telegram_user_id=42, chat_id="42"
    )
    journal.committed_reply.return_value = first
    assert (
        Runtime.respond_telegram_delegated_work(
            runtime, turn, telegram_user_id=42, chat_id="42"
        )
        is first
    )
    runtime._voice_identity.confirm_message.assert_called_once_with(turn, 42, "42")
    journal.commit_reply.assert_called_once()
    runtime._delegated_work_commands.prepare.assert_not_called()


@pytest.fixture
def telegram_turn(runtime):
    owner = str(runtime._dashboard_owner_principal_id)
    binding = str(runtime._dashboard_principal_binding_id)
    runtime._telegram_principal_bindings = TelegramPrincipalBindings((
        TelegramPrincipalBinding(42, owner, ("42",), binding),
    ))
    return ConversationTurn.private(
        "tenant", "fixture", owner, "telegram:42", "telegram:42:123",
        "Is het gelukt?", "2026-10-12T10:00:00Z",
    )


@pytest.mark.parametrize("event", ["answer", "replay", "miss"])
def test_telegram_status_reads_previous_work_once(runtime, telegram_turn, monkeypatch, event):
    from eva.adapters.postgres import work_reply
    from eva.bootstrap.delegated_work_commands import DelegatedWorkConversationCommands

    service = Mock(
        owner_principal_id=runtime._dashboard_owner_principal_id,
        principal_binding_id=runtime._dashboard_principal_binding_id,
    )
    service.now.return_value = datetime(2026, 10, 12, 10, tzinfo=UTC)
    service.available_for.return_value = True
    runtime._delegated_work_commands = DelegatedWorkConversationCommands(service=service)
    journal = runtime._journal.return_value
    def read(*_):
        journal.admit.assert_called_once_with(telegram_turn)
        journal.committed_reply.assert_called_once_with(telegram_turn)
        return () if event == "miss" else (SimpleNamespace(state="stopped", stop_requested_at=None),)
    lookup = Mock(side_effect=read)
    monkeypatch.setattr(work_reply, "preceding_work", lookup)
    if event == "replay":
        journal.committed_reply.return_value = object()
    journal.commit_reply.side_effect = lambda turn, reply: reply
    reply = Runtime.respond_telegram_delegated_work(
        runtime, telegram_turn, telegram_user_id=42, chat_id="42"
    )
    if event == "replay":
        assert reply is journal.committed_reply.return_value
        lookup.assert_not_called()
    else:
        lookup.assert_called_once_with(service, telegram_turn)
    if event == "answer":
        assert reply is not None
        assert "gestopt" in reply.text
        journal.commit_reply.assert_called_once_with(telegram_turn, reply)
    else:
        journal.commit_reply.assert_not_called()
        if event == "miss":
            assert reply is None
    service.execute.assert_not_called()


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("revoked", ["telegram", "store"])
def test_telegram_revoked_during_admission_blocks_reply_and_execution(
    runtime, telegram_turn, replay, revoked
):
    journal = runtime._journal.return_value
    journal.committed_reply.return_value = Mock() if replay else None
    commands = runtime._delegated_work_commands
    if revoked == "telegram":
        def revoke(turn):
            runtime._telegram_principal_bindings = TelegramPrincipalBindings((
                TelegramPrincipalBinding(42, turn.principal_id, ("42",), str(UUID(int=3))),
            ))

        journal.admit.side_effect = revoke
    else:
        commands.validate_authority.side_effect = [None, RuntimeError("owner revoked")]
    with pytest.raises(RuntimeError, match="binding changed|owner revoked"):
        Runtime.respond_telegram_delegated_work(
            runtime, telegram_turn, telegram_user_id=42, chat_id="42"
        )
    commands.prepare.return_value.assert_not_called()
    journal.commit_reply.assert_not_called()


@pytest.mark.parametrize(
    "decision, reason", [(1, "quota"), (0, "quota"), (False, ""), (False, None)]
)
def test_invalid_budget_result_cannot_mark_queued(runtime, decision, reason):
    turn, answer = Runtime.dashboard_turn(runtime, "hallo")
    runtime._cold_path.submit.return_value = SimpleNamespace(
        admitted=decision, reason=reason
    )
    with pytest.raises(ConversationConflict):
        Runtime.after_response(runtime, turn, answer)
    journal = runtime._journal.return_value
    journal.memory_queued.assert_not_called()
    journal.memory_skipped.assert_not_called()


@pytest.mark.parametrize(
    "provider, mode", [("fixture", "dream"), ("owner-memory-controls", "immediate")]
)
def test_only_user_text_can_be_retained(runtime, provider, mode):
    runtime.respond.return_value = Mock(provider=provider, text="Dit is een verzinsel.")
    turn, answer = Runtime.dashboard_turn(runtime, "Vandaag fiets ik.")
    runtime._cold_path.submit.return_value = SimpleNamespace(
        admitted=False, reason="quota"
    )
    Runtime.after_response(runtime, turn, answer)
    (document,) = runtime._cold_path.submit.call_args.args
    assert document.content == "Gebruiker (directe bron): Vandaag fiets ik."
    assert document.retention_mode == mode
    journal = runtime._journal.return_value
    journal.memory_queued.assert_not_called()
    journal.memory_skipped.assert_called_once_with(
        turn,
        journal.load.return_value,
        operation_document_id=document.document_id,
        reason="quota",
    )
