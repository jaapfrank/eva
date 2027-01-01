"""Model accounting remains scoped with old rows and identical message prefixes."""
from dataclasses import replace
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import TimelineScope, require_timeline_schema
from tests.postgres.test_conversation_usage_journal import _turn
from tests.postgres.test_timeline_type_time_index import config, upgrade
from tests.postgres.test_scheduled_failure_return import database  # noqa: F401


@pytest.mark.parametrize("prior", ["empty", "pending", "unmeasured", "partial", "measured"])
def test_direct_command_only_reports_zero_for_an_empty_journal(database, monkeypatch, prior):
    from eva.application.conversation import ConversationModelUsage
    from tests.application.test_spoken_house_lights import scenario, turn

    flow, _, posts, _, model = scenario(monkeypatch)
    message = turn(text="Zet alle lampen uit.", principal="tester")
    journal = PostgresConversationJournal(database, TimelineScope(tenant_id=uuid4(), installation_id=uuid4()))
    journal.admit(message)
    if prior != "empty":
        request = journal.begin_model_request(message)
        if prior != "pending":
            usage = (ConversationModelUsage.unmeasured() if prior == "unmeasured" else
                     getattr(ConversationModelUsage, prior)(
                         model_attempts=1, tool_calls=0, input_tokens=25, output_tokens=4))
            journal.complete_model_request(message, request, usage)

    before = journal.model_usage(message)
    reply = flow.respond(message, model_journal=journal)
    assert reply.provider == "eva:direct-command" and not model.calls and len(posts) == 1
    assert journal.model_usage(message) == before
    if prior == "empty":
        assert before == ConversationModelUsage.unmeasured()
        assert reply.model_usage == ConversationModelUsage.measured(
            model_attempts=0, input_tokens=0, output_tokens=0, tool_calls=0)
    else:
        assert reply.model_usage == before
        assert before.measurement == ("measured" if prior == "measured" else "partial")
    journal.commit_reply(message, reply)
    assert journal.committed_reply(message) == reply


def test_forward_migration_and_long_common_prefix(database):  # noqa: F811
    scope = TimelineScope(tenant_id=uuid4(), installation_id=uuid4())
    journal = PostgresConversationJournal(database, scope, maximum_model_requests=1)
    first = replace(_turn(), message_id="é" * 120 + "1")
    second = replace(first, message_id="é" * 120 + "2")
    journal._begin_model_request(first)
    command.downgrade(config(database), "4e_0016_sensor_inbox")
    with pytest.raises(RuntimeError, match="schema head differs"):
        require_timeline_schema(database)
    with pytest.raises(RuntimeError, match="schema head differs"):
        require_timeline_schema(database, runtime=True)
    assert upgrade(database).final_revision == "4e_0017_model_lookup"
    require_timeline_schema(database)
    assert journal.model_usage(first).model_attempts == 1
    assert journal.model_usage(second).model_attempts is None
    journal._begin_model_request(second)
    assert journal.model_usage(second).model_attempts == 1
    other = PostgresConversationJournal(database, TimelineScope(
        tenant_id=scope.tenant_id, installation_id=uuid4()))
    assert other.model_usage(first).model_attempts is None
    with database.begin() as conn:
        journal._scope(conn)
        assert not conn.scalar(sa.text(
            "SELECT has_table_privilege(current_user, 'public.eva_alembic_version', 'SELECT')"
        ))
        restricted = Mock(spec=sa.Engine)
        restricted.connect.return_value = nullcontext(conn)
        require_timeline_schema(restricted, runtime=True)
        conn.execute(sa.text("SET LOCAL enable_seqscan = off"))
        rows = conn.execute(sa.text(
            "EXPLAIN SELECT event_id FROM eva_core.operational_events "
            "WHERE tenant_id=:tenant AND installation_id=:installation AND model_message_key=:key"
        ), dict(tenant=scope.tenant_id, installation=scope.installation_id, key=first.message_id[:120]))
        assert "ix_operational_events__model_message" in " ".join(rows.scalars())
