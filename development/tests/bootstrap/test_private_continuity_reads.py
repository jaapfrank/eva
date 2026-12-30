"""Private replies retain their individual authority in a shared journal read."""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import sqlalchemy as sa

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.application.conversation import GroundedReply, RecentConversationMessage
from eva.bootstrap import private_continuity as continuity
from tests.postgres.test_conversation_usage_journal import _turn


def _document(name, second):
    source = replace(_turn(), message_id=name, occurred_at=f"2026-08-25T09:00:{second:02d}Z")
    return SimpleNamespace(**{key: getattr(source, key) for key in (
        "tenant_id", "installation_id", "principal_id", "conversation_id", "audience",
        "project_id", "occurred_at")}, source_ref=name, content="Vraag " + name)


def _journal():
    db = sa.create_engine("postgresql+psycopg://")
    return PostgresConversationJournal(db, TimelineScope.for_installation("tenant", "installation"))


def _event(doc):
    turn = continuity._source_turn(doc)
    reply = GroundedReply(turn.conversation_id, turn.message_id, "Reactie " + turn.message_id,
                          (), turn.occurred_at, "fixture")
    return SimpleNamespace(event_type="REPLY_COMMITTED", occurred_at=datetime.fromisoformat(turn.occurred_at),
                           payload={"data": PostgresConversationJournal._reply_data(turn, reply)})


def test_one_batch_rechecks_each_source_and_preserves_input_order():
    docs = tuple(_document(name, i) for i, name in enumerate(("b", "c", "a")))
    journal = _journal()
    rows = {"conversation:" + doc.source_ref: [_event(doc)] for doc in reversed(docs)}
    rows["conversation:c"][0].payload["data"]["principal_id"] = "other"
    journal._timeline.interest_events = Mock(return_value=rows)
    runtime = SimpleNamespace(_journal=lambda _: journal)
    answers = continuity._committed_private_replies(runtime, docs)
    assert [r.text if r else None for r in answers] == ["Reactie b", None, "Reactie a"]
    journal._timeline.interest_events.assert_called_once()
    rows["conversation:b"].clear()
    assert continuity._committed_private_replies(runtime, docs)[0] is None


def test_rejected_batch_isolates_damaged_thread_and_keeps_good_one():
    docs = (_document("first", 1), _document("second", 2))
    journal = _journal()
    journal._timeline.interest_events = Mock(side_effect=ValueError("invalid digest"))
    journal._timeline.events = Mock(side_effect=[ValueError("invalid digest"), [_event(docs[1])]])
    replies = continuity._committed_private_replies(SimpleNamespace(_journal=lambda _: journal), docs)
    assert replies[0] is None and replies[1] is not None and replies[1].text == "Reactie second"


def test_full_local_window_rejects_ties_and_future_documents_before_reply_io():
    caller = replace(_turn(), occurred_at="2026-08-25T09:00:20Z")
    local = tuple(RecentConversationMessage("user", str(i), caller.occurred_at) for i in range(12))
    runtime = SimpleNamespace(_journal=Mock())
    found = ((_document("future", 21), None), (_document("tie", 20), None))
    result = continuity.engine().continuity_window(runtime, caller, local, found, False)
    assert result == local
    runtime._journal.assert_not_called()


def test_window_batches_only_the_two_retained_exchange_threads():
    caller = replace(_turn(), occurred_at="2026-08-25T09:00:20Z")
    docs = tuple(_document(name, i) for i, name in enumerate(("first", "second")))
    journal = _journal()
    rows = {"conversation:" + doc.source_ref: [_event(doc)] for doc in docs}
    journal._timeline.interest_events = Mock(return_value=rows)
    journal._timeline.events = Mock(side_effect=AssertionError("unexpected individual read"))
    runtime = SimpleNamespace(_journal=lambda _: journal)
    found = tuple((doc, None) for doc in reversed(docs))
    result = continuity.engine().continuity_window(runtime, caller, (), found, False)
    assert [row.occurred_at for row in result] == [doc.occurred_at for doc in docs]
    assert all(("Reactie " + doc.source_ref) in row.text for row, doc in zip(result, docs))
    journal._timeline.interest_events.assert_called_once()
    journal._timeline.events.assert_not_called()
