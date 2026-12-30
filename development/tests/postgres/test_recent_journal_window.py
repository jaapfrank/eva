"""Recent dialogue must match the complete scoped order, including tied seconds."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import TimelineScope, operational_events
from eva.application.conversation import ConversationTurn
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from tests.postgres.test_scheduled_failure_return import database


def test_recent_preserves_ties_exclusion_and_sparse_project_history(database):
    scope = TimelineScope(uuid4(), uuid4())
    journal = PostgresConversationJournal(database, scope)
    turn = ConversationTurn.private(str(scope.tenant_id), str(scope.installation_id),
        "person", "conversation", "current", "Test", "2026-01-03T00:00:00Z")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows = []

    def add(index, second, *, paired=True, **changes):
        message = f"message:{index:04d}"
        for sequence, kind in enumerate(("INGRESS_COMMITTED", "REPLY_COMMITTED"), 1):
            if sequence == 2 and not paired:
                break
            payload: JsonValue = {"data": {"principal_id": turn.principal_id, "conversation_id": turn.conversation_id,
                                "message_id": message, "text": f"{index}/{sequence}", **changes}}
            rows.append(dict(tenant_id=scope.tenant_id, installation_id=scope.installation_id,
                event_id=uuid4(), thread_id=message, checkpoint_id=message, sequence=sequence,
                event_type=kind, payload=payload, payload_sha256=bytes.fromhex(canonical_sha256(payload)),
                occurred_at=start + timedelta(seconds=second)))

    # More than a window in the same second. The newest thread and its reply
    # depend on both secondary sort keys, independent of physical row order.
    for index in range(160):
        add(index, 1)
    add(160, 2, principal_id="other")
    add(161, 2, conversation_id="other")
    add(162, 2, content_compaction={})
    add(163, 2, content_erasure={})
    add(164, 2, project_id="project")
    with database.begin() as connection:
        connection.execute(operational_events.insert(), rows)
    recent = journal.recent(turn, limit=3, exclude_message_id="message:0159")
    assert [item.text for item in recent] == ["157/2", "158/1", "158/2"]

    # A busy unrelated conversation can push a valid ingress beyond the
    # prefix while older replies are still near the top of the reply index.
    rows.clear()
    add(165, 3, paired=False)
    for index in range(166, 330):
        add(index, index, paired=False, principal_id="other")
    with database.begin() as connection:
        connection.execute(operational_events.insert(), rows)
    assert [item.text for item in journal.recent(turn, limit=3)] == ["159/1", "159/2", "165/1"]
    project = replace(turn, project_id="project")
    assert [item.text for item in journal.recent(project)] == ["164/1", "164/2"]
    assert journal.recent(replace(turn, project_id="absent")) == ()
