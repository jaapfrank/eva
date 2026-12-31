"""One authorized proof lookup per selection. Never substitute a different exchange."""
from dataclasses import replace
from datetime import timedelta
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from eva.adapters.postgres.current_catalog import metadata
from eva.adapters.postgres.people_memory_overview import PostgresPeopleMemoryOverview
from eva.application.people_memory_overview import PeopleMemoryOverviewError
from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from tests.postgres.test_people_memory_overview import (
    NOW, people_memory_engine as people_memory_engine, selected_private_case as selected_private_case,
)


def test_reference_batch_matches_exact_reads_in_requested_order_and_rechecks_erasure(selected_private_case):
    c = selected_private_case
    doc, a = c.seed("earlier", project=None)
    _, b = c.seed("later", project=None)
    _, alias = c.seed("bridge", project=None, principal="telegram:101", conversation="telegram:101")
    _, other = c.seed("not-mine", project=None, principal="other")
    refs = (b, a, other, (*a[:2], "different"), b, alias)
    expected = tuple(c.reader.document_reference(*ref, now=NOW) for ref in refs)
    assert expected[0] and expected[1] and expected[5] and expected[2:4] == (None, None)
    statements = []

    def statement(conn, cursor, statement, params, context, many):
        if statement.startswith("SELECT ") and "operational_events" in statement:
            statements.append(statement)

    event.listen(c.engine, "before_cursor_execute", statement)
    try:
        assert c.reader.document_references(refs, now=NOW) == expected
    finally:
        event.remove(c.engine, "before_cursor_execute", statement)
    assert len(statements) == 1
    c.outbox.erase_content(principal_sha256=hashlib.sha256(doc.principal_id.encode()).hexdigest(),
                           document_id=doc.document_id, operation_sha256="ba" * 32, erased_at=NOW)
    c.reader._bindings = None
    assert c.reader.document_references((alias, a, b), now=NOW) == (None, None, expected[0])


def test_batch_requires_current_authority_even_if_every_reference_will_miss(selected_private_case):
    c = selected_private_case
    ref = ("nobody", "unknown", "unknown")
    for invalid in ((), (ref,) * 51, (("", "source", "evidence"),)):
        with pytest.raises(ValueError):
            c.reader.document_references(invalid, now=NOW)
    bindings = metadata.tables["eva_core.principal_bindings"]
    with c.engine.begin() as conn:
        conn.execute(sa.update(bindings).where(bindings.c.tenant_id == c.authority.tenant_id,
            bindings.c.principal_binding_id == c.binding).values(status="revoked"))
    with pytest.raises(PeopleMemoryOverviewError, match="binding is not current"):
        c.reader.document_references((ref,), now=NOW)


def test_admission_bound_to_thread_and_source_before_timeline_validation(selected_private_case):
    c = selected_private_case
    doc, _ = c.seed("admission", project=None)
    overview = PostgresPeopleMemoryOverview(c.engine, tenant_id=doc.tenant_id, installation_id=doc.installation_id)
    timeline = c.outbox._timeline
    thread = c.outbox._thread_id(doc.document_id)
    state, events = timeline.load(thread), timeline.events(thread)
    assert overview._validate_memory_timeline(state, events) == "processing"
    with pytest.raises(PeopleMemoryOverviewError, match="admission is malformed"):
        overview._validate_memory_timeline(replace(state, thread_id="memory-retain:" + "ab" * 32), events)


def test_preference_proof_failures_never_advance_the_exchange():
    q = {"principal_id": "p", "conversation_id": "dashboard:f", "message_id": "m", "text": "Test"}
    row = SimpleNamespace(thread_id="conversation:m", message_id="m", channel="dashboard:f",
                          principal_id="p", occurred_at=NOW - timedelta(seconds=2),
                          payload={"data": q}, payload_sha256=bytes(32))
    fetch = Mock()
    native = engine()
    with pytest.raises(PeopleMemoryOverviewError, match="evidence hash differs"):
        native.retention_preference_rows(None, [row], NOW, fetch)
    fetch.assert_not_called()
    data: dict[str, JsonValue] = {**q, "kind": "conversation_reply", "text_sha256": "00" * 32}
    reply: dict[str, JsonValue] = {"data": data}
    answer = SimpleNamespace(payload=reply, occurred_at=NOW - timedelta(seconds=1),
                             payload_sha256=bytes.fromhex(canonical_sha256(reply)))
    args = ([row], {row.thread_id: q}, {row.thread_id: answer}, NOW)
    entry, = native.retention_preference_replies(*args)
    assert entry.text == "Test" and entry.reply is entry.replied_at is None
    answer.payload_sha256 = bytes(32)
    with pytest.raises(PeopleMemoryOverviewError, match="evidence hash differs"):
        native.retention_preference_replies(*args)
