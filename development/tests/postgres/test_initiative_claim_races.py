"""Competing workers cannot adopt expired revisions or duplicate conversation links."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from eva.adapters.postgres.conversation_actions import PostgresConversationActions, PostgresPersonalInterestStore
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict, ConversationTurn,
)

NOW = datetime(2026, 9, 10, 12, tzinfo=UTC)


def _interest(timeline, label, *, deadline=None):
    intent = "personal-interest:" + label
    thread = "intent:" + intent
    when = NOW if deadline else NOW - timedelta(seconds=1)
    timeline.create_thread(thread_id=thread, checkpoint_id=thread + ":adopted",
        occurred_at=when, operation_id=intent, event_type="PERSONAL_INTENT_ADOPTED",
        phase="intent_adopted", status="active",
        data={"intent_id": intent, "principal_id": "owner", "conversation_id": "private",
              "source_message_id": label, "title": "Synthetic", "motivation": "Test",
              "next_exploration": "Explore"})
    if deadline:
        timeline.transition(thread_id=thread, expected_revision=1, checkpoint_id=thread + ":claimed",
            operation_id=intent, occurred_at=NOW, phase="exploration_claimed", status="waiting_for_proof",
            event_type="PERSONAL_EXPLORATION_CLAIMED", data={"intent_id": intent}, deadline=deadline)
    return thread


def test_a_full_page_of_live_leases_cannot_hide_available_work(postgres_engine):
    store = PostgresPersonalInterestStore(postgres_engine)
    scope = {"tenant_id": "claim-lease-window", "installation_id": "synthetic"}
    timeline = store._actions._timeline_for(**scope)
    available = _interest(timeline, "available")
    for index in range(32):
        _interest(timeline, f"live-{index}", deadline=NOW + timedelta(seconds=60))
    claim = store.claim_next(**scope, now=NOW)
    assert claim is not None and claim.thread_id == available and claim.revision == 2
    assert store.claim_next(**scope, now=NOW) is None
    recovered = store.claim_next(**scope, now=NOW + timedelta(seconds=60))
    assert recovered is not None and recovered.thread_id != available and recovered.revision == 4


def test_concurrent_stop_wins_expiry_and_next_candidate_still_runs(postgres_engine, monkeypatch):
    store = PostgresPersonalInterestStore(postgres_engine)
    scope = {"tenant_id": "claim-stop-race", "installation_id": "synthetic"}
    timeline = store._actions._timeline_for(**scope)
    stopped = _interest(timeline, "stopped", deadline=NOW + timedelta(seconds=1))
    available = _interest(timeline, "available")
    recover = type(timeline).record_recovery_failure

    def stop_then_recover(self, **kwargs):
        assert kwargs["thread_id"] == stopped
        timeline.transition(thread_id=stopped, expected_revision=2, checkpoint_id=stopped + ":stop",
            event_type="PERSONAL_INTENT_STOPPED", phase="personal_stopped", status="completed",
            occurred_at=kwargs["occurred_at"], data={"reason": "synthetic"})
        return recover(self, **kwargs)

    monkeypatch.setattr(type(timeline), "record_recovery_failure", stop_then_recover)
    claim = store.claim_next(**scope, now=NOW + timedelta(seconds=1))
    assert claim is not None and claim.thread_id == available
    assert timeline.load(stopped).phase == "personal_stopped"


def test_competing_conversation_link_has_only_one_durable_event(postgres_engine):
    actions = PostgresConversationActions(postgres_engine)
    turn = ConversationTurn.private("claim-link-race", "synthetic", "owner", "private", "message",
                                    "Synthetic", "2026-09-10T12:00:00Z")
    timeline = actions._timeline(turn)
    thread = "conversation:" + turn.message_id
    timeline.create_thread(thread_id=thread, checkpoint_id=thread + ":ingress", occurred_at=NOW, data={})
    call = ConversationActionCall("adopt", "adopt_personal_interest", {})
    receipt = ConversationActionReceipt(call, {"intent_id": "personal-interest:test"})
    linked = False

    def competing_link(connection, cursor, statement, parameters, context, executemany):
        nonlocal linked
        if not linked and "history_payload" in statement and statement.lstrip().startswith("SELECT"):
            linked = True
            actions._link_to_conversation(turn, receipt)

    event.listen(postgres_engine, "after_cursor_execute", competing_link)
    try:
        actions._link_to_conversation(turn, receipt)
    finally:
        event.remove(postgres_engine, "after_cursor_execute", competing_link)
    assert linked
    assert [item.event_type for item in timeline.events(thread)] == ["INGRESS_COMMITTED", "PERSONAL_INTENT_LINKED"]
    with pytest.raises(ConversationConflict, match="link differs"):
        actions._link_to_conversation(turn, ConversationActionReceipt(call, {"intent_id": "personal-interest:other"}))
    assert timeline.load(thread).revision == 2
