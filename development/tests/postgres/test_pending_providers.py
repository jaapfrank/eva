"""Probe the real scoped SQL over a minimal event index, without dispatching tools."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
import sqlalchemy as sa

from eva.adapters.postgres import operational_timeline as journal
from eva.adapters.postgres.conversation_actions import PostgresConversationActions, isolated_conversation_tools
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.application.conversation import ConversationTurn


TURN = ConversationTurn.private("tenant", "home", "owner", "dashboard:one", "request", "Lees", "2026-04-04T06:00:00Z")


def provider(engine, *names):
    return PostgresExternalConversationTools(engine, Mock(action_names=names), Mock())


@pytest.fixture
def store(monkeypatch):
    engine = sa.create_engine("sqlite://")
    events = sa.Table("events", sa.MetaData(), sa.Column("tenant_id", sa.Uuid),
                      sa.Column("installation_id", sa.Uuid), sa.Column("thread_id", sa.Text),
                      sa.Column("sequence", sa.Integer))
    events.create(engine)
    monkeypatch.setattr(journal, "operational_events", events)
    monkeypatch.setattr(journal.PostgresOperationalTimeline, "_scope", lambda *_: None)
    backend = SimpleNamespace(url=sa.engine.make_url("postgresql://"), begin=Mock(side_effect=engine.begin))
    yield backend, events
    engine.dispose()


@pytest.mark.parametrize("index", [0, 3])
def test_one_empty_probe_per_engine_including_scoped_multi_action_providers(store, monkeypatch, index):
    engine, events = store
    other = SimpleNamespace(url=engine.url, begin=Mock(side_effect=engine.begin.side_effect))
    tools = (provider(engine, "one", "two"), provider(engine, "three"),
             provider(other, "four"), provider(other, "five"))
    actions = PostgresConversationActions(engine, external_tools=tools)
    scope = journal.TimelineScope.for_installation("tenant", "home")
    thread = tools[0]._thread_id(TURN, "one", index)
    with engine.begin() as connection:
        connection.execute(events.insert(), [
            dict(tenant_id=scope.tenant_id, installation_id=UUID(int=1), thread_id=thread, sequence=1),
            dict(tenant_id=UUID(int=1), installation_id=scope.installation_id, thread_id=thread, sequence=1),
        ])
    engine.begin.reset_mock()
    monkeypatch.setattr(journal.PostgresOperationalTimeline, "events", Mock(side_effect=AssertionError))
    with isolated_conversation_tools("one", "two", "three", "four", "five"):
        assert (actions.pending_step(TURN, step_index=index) if index else actions.pending(TURN)) is None
    engine.begin.assert_called_once_with()
    other.begin.assert_called_once_with()


@pytest.mark.parametrize("index", [0, 2])
def test_orphan_history_keeps_normal_validation_and_priority(store, monkeypatch, index):
    engine, events = store
    first, second = provider(engine, "one"), provider(engine, "two")
    actions = PostgresConversationActions(engine, external_tools=(first, second))
    timeline = first._timeline(TURN)
    thread = first._thread_id(TURN, "one", index)
    with engine.begin() as connection:
        connection.execute(events.insert(), dict(tenant_id=timeline._scope_value.tenant_id,
                           installation_id=timeline._scope_value.installation_id, thread_id=thread, sequence=2))
    assert not timeline.existing_threads((thread,))
    check = Mock(side_effect=journal.OperationalTimelineError("corrupt payload"))
    monkeypatch.setattr(journal.PostgresOperationalTimeline, "events", check)
    with pytest.raises(journal.OperationalTimelineError, match="corrupt payload"):
        actions.pending_step(TURN, step_index=index) if index else actions.pending(TURN)
    check.assert_called_once_with(thread)


def test_overridden_provider_stays_in_order_and_stops_before_next_group(store, monkeypatch):
    engine, _ = store
    first, second, third = [provider(engine, name) for name in ("one", "two", "three")]
    actions = PostgresConversationActions(engine, external_tools=(first, second, third))
    result = object()
    second.pending = Mock(return_value=result)
    history = Mock(return_value=())
    monkeypatch.setattr(journal.PostgresOperationalTimeline, "events", history)
    assert actions.pending_step(TURN, step_index=1) is result
    second.pending.assert_called_once_with(TURN, step_index=1)
    history.assert_called_once_with(first._thread_id(TURN, "one", 1))
    engine.begin.assert_not_called()
