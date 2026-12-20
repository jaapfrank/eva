"""Verify the owner trace against an isolated, migrated PostgreSQL journal."""
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from sqlalchemy import event

from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.bootstrap.conversation_trace import _display, traces
from eva.bootstrap.outcome_replay import _private_sources
from eva.contracts.canonical_json import canonical_sha256
from tests.postgres.test_people_memory_overview import (
    NOW, people_memory_engine, selected_private_case,  # noqa: F401
)
from tests.postgres.test_preference_sources import _seed, _stamp
from tests.postgres.test_outcome_practice import _step


def _read(case, *, telegram=False, before=None):
    owner = PostgresOwnerInitiatives(case.engine, tenant_id=case.query.tenant_id,
        installation_id=case.query.installation_id, owner=case.owner, binding=case.binding,
        authority_scope=case.authority)
    principals = {str(case.owner)}
    if telegram:
        principals.add("telegram:101")
    with case.engine.begin() as conn:
        owner._authorize(conn, NOW)
        private = _private_sources(conn, owner, principals, NOW)
        def readonly(conn, cursor, statement, params, context, many):
            assert statement.strip().startswith("SELECT ")
        event.listen(conn, "before_cursor_execute", readonly)
        return traces(conn, owner, principals, NOW, private, before=before)


def test_trace_reads_bound_exchanges_and_only_host_fields(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "voice", 120, "Welke afspraken heb ik?", "Je bent vrij.", delay=15, conversation="voice:private")
    _step(c, doc, conflict=True)
    _step(c, doc, index=1, start=4, delay=1, name="private_action_do_not_copy")
    turn, = _read(c)
    assert turn["id"] == canonical_sha256([doc.tenant_id, doc.installation_id, doc.principal_id,
                                             doc.conversation_id, doc.source_ref])
    assert turn["channel"] == "voice"
    assert turn["status"] == "reply_committed"
    assert turn["question"] == "Welke afspraken heb ik?" and turn["answer"] == "Je bent vrij."
    assert [s["status"] for s in turn["steps"]] == [
        "admitted", "admitted", "prepared", "dispatched", "conflict", "prepared", "dispatched",
        "proof_recorded", "reply_committed"]
    assert {s["action"] for s in turn["steps"]} == {"", "discover_connector_tools"}
    assert all(value not in repr(turn) for value in (doc.source_ref, doc.principal_id, "private_action", "private-marker"))
    assert [turn] == _read(c)
    c.outbox.erase_content(principal_sha256=sha256(doc.principal_id.encode()).hexdigest(),
                           document_id=doc.document_id, operation_sha256="b4" * 32, erased_at=NOW)
    assert not _read(c)


def test_telegram_alias_and_retention_window(selected_private_case):
    c = selected_private_case
    _seed(c, "telegram", 130, "Wat nu?", conversation="telegram:101", principal="telegram:101")
    _seed(c, "group", 120, "Geheim", conversation="telegram:-101")
    _seed(c, "expired", 110, "Verlopen", retention_until=_stamp(5))
    _seed(c, "old", 15*86400, "Oud")
    _seed(c, "project", 100, "Andere bron", project="project")
    _seed(c, "silent", 60, "Stil?", "Stille reactie", silent=True)
    _seed(c, "future", -5, "Later")
    one, two = _read(c, telegram=True)
    assert one["channel"] == "dashboard" and one["status"] == "silent" and not one["answer"]
    assert two["channel"] == "telegram" and two["status"] == "open"
    assert _read(c) == [one]
    assert _read(c, telegram=True, before=NOW-timedelta(seconds=60)) == [two]


def test_model_admission_failure_and_stop_are_separate(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "model", 30, "Vertel.")
    at = datetime.fromisoformat(doc.occurred_at)
    identity = dict(principal_id=doc.principal_id, conversation_id=doc.conversation_id, message_id=doc.source_ref)
    thread = "conversation-model:request"
    c.timeline.create_thread(thread_id=thread, checkpoint_id=thread+":admitted", occurred_at=at,
        data=dict(identity, request_id="request"), event_type="CONVERSATION_MODEL_ADMITTED", phase="model_admitted")
    assert _read(c)[0]["status"] == "open"
    c.timeline.transition(thread_id=thread, expected_revision=1, checkpoint_id=thread+":recorded",
        occurred_at=at+timedelta(seconds=1), phase="model_recorded", status="completed",
        data=dict(identity, request_id="request", outcome="failed"), event_type="CONVERSATION_MODEL_RECORDED")
    assert _read(c)[0]["status"] == "failed"
    stop = "conversation-stop:"+canonical_sha256({**identity})
    c.timeline.create_thread(thread_id=stop, checkpoint_id=stop+":requested", occurred_at=at+timedelta(seconds=3),
        data=identity, event_type="CONVERSATION_STOP_REQUESTED", phase="stop_requested", status="completed")
    row, = _read(c)
    assert row["status"] == "stopped"
    assert [s["status"] for s in row["steps"]] == ["admitted", "failed", "requested"]


@pytest.mark.parametrize("secret", ["Bearer example", "api_key: sample", "123456", "naam@example.org",
    "/kluis test", "wachtwoord: kort", "https://example.test", "abc"*200 + " secret"])
def test_redaction_checks_entire_exchange(secret):
    assert _display(secret, "echo") == ("[afgeschermd]", "[afgeschermd]")
    assert _display("echo", secret) == ("[afgeschermd]", "[afgeschermd]")



@pytest.mark.parametrize("case", ["delivered", "ambiguous", "other_chat", "wrong_hash", "wrong_owner"])
def test_telegram_delivery_requires_exact_reply_and_private_route(selected_private_case, case):
    from dataclasses import replace
    from eva.application.conversation import ConversationTurn, GroundedReply
    from eva.application.telegram_ingress import TelegramInboundMessage, TelegramCoreReply
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
    from tests.postgres.test_people_memory_overview import _document

    c = selected_private_case
    channel, message = "telegram:101", "telegram:101:123"
    source = ConversationTurn.private(c.query.tenant_id, c.query.installation_id,
        channel, channel, message, "Alles goed?", _stamp(30))
    c.outbox.enqueue(replace(_document("telegram"), tenant_id=source.tenant_id, installation_id=source.installation_id,
        principal_id=channel, audience=source.audience, conversation_id=channel, source_ref=message,
        document_id=f"{channel}:exchange:{message}", evidence_ref="conversation-reply:"+message,
        content="Gebruiker (directe bron): "+source.text, occurred_at=source.occurred_at, retention_mode="dream"))
    journal = PostgresConversationJournal(c.engine, c.reader._scope)
    journal.admit(source)
    journal.commit_reply(source, GroundedReply(channel, message, "Ja.", (), _stamp(20), "test"))
    store = PostgresTelegramIngressStore(c.engine, tenant_id=source.tenant_id, installation_id=source.installation_id)
    job = store.admit(TelegramInboundMessage(150, "101", 123, 101, NOW-timedelta(seconds=30), source.text),
                      principal_id="telegram:other" if case == "wrong_owner" else channel)
    assert job is not None
    text = "Nee." if case == "wrong_hash" else "Ja."
    prepared = store.prepare_reply(job, TelegramCoreReply(channel, message, text, sha256(text.encode()).hexdigest()),
                                   now=NOW-timedelta(seconds=10))
    claimed = store.claim_delivery(prepared, now=NOW-timedelta(seconds=5))
    assert claimed is not None
    assert _read(c, telegram=True)[0]["steps"][-1]["kind"] == "reply"
    if case == "ambiguous":
        store.mark_delivery_ambiguous(claimed, RuntimeError("private error"), now=NOW)
    else:
        store.acknowledge_delivery(claimed, "telegram:102:160" if case == "other_chat" else "telegram:101:160", now=NOW)
    row, = _read(c, telegram=True)
    if case in {"delivered", "ambiguous"}:
        assert row["steps"][-1]["kind"] == "telegram"
        assert row["steps"][-1]["status"] == ("delivery_ambiguous" if case == "ambiguous" else "delivery_acknowledged")
        assert "Telegram" in row["next_step"]
    else:
        assert len(row["steps"]) == 1
    assert "private error" not in repr(row)



def test_dispatch_belongs_to_admitted_operation_only(selected_private_case):
    from types import SimpleNamespace
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools

    c = selected_private_case
    doc = _seed(c, "dispatch", 90, "Heb je het gevonden?")
    _step(c, doc, start=1, timeout=True)
    identity = dict(principal_id=doc.principal_id, conversation_id=doc.conversation_id, message_id=doc.source_ref)
    turn = SimpleNamespace(tenant_id=doc.tenant_id, installation_id=doc.installation_id, **identity)
    op = PostgresExternalConversationTools._historical_operation_id(turn, "discover_connector_tools", {})
    for operation in (op, "unrelated"):
        data = dict(identity, operation_id=operation)
        thread = "conversation-dispatch:"+canonical_sha256({**data})
        c.timeline.create_thread(thread_id=thread, checkpoint_id=thread+":admitted",
            occurred_at=NOW-timedelta(seconds=89), data=data, event_type="CONVERSATION_DISPATCH_ADMITTED",
            phase="dispatch_admitted", status="completed")
    row, = _read(c)
    assert row["status"] == "failed"
    assert [s["status"] for s in row["steps"]] == [
        "admitted", "prepared", "dispatch_admitted", "dispatched", "timed_out"]


def test_replay_excludes_erased_ingress_even_if_original_retained(selected_private_case):
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal

    c = selected_private_case
    doc = _seed(c, "redacted", 30, "Mijn wachtwoord is kort.", "kort")
    row, = _read(c)
    assert row["question"] == row["answer"] == "[afgeschermd]"
    assert "kort" not in repr(row)
    PostgresConversationJournal(c.engine, c.reader._scope).erase_message_content(
        principal_id=doc.principal_id, message_id=doc.source_ref, operation_sha256="b4"*32, erased_at=NOW)
    assert not _read(c)


def test_interrupted_request_without_memory_has_status_only_and_no_wall_fallback(selected_private_case):
    from eva.application.conversation import ConversationTurn, GroundedReply
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    c = selected_private_case
    journal = PostgresConversationJournal(c.engine, c.reader._scope)
    def admit(channel, key, seconds):
        source = ConversationTurn.private(c.query.tenant_id, c.query.installation_id,
            str(c.owner), channel, key, "Bewaar dit nergens", _stamp(seconds))
        journal.admit(source)
        return source

    admit("voice:unknown", "wall", 80)
    source = admit(f"dashboard:{c.binding}", "aborted", 40)
    identity = dict(principal_id=source.principal_id, conversation_id=source.conversation_id,
                    message_id=source.message_id, request_id="example")
    thread = "conversation-model:example"
    c.timeline.create_thread(thread_id=thread, checkpoint_id=thread+":admitted", occurred_at=NOW-timedelta(seconds=35),
                            data=identity, event_type="CONVERSATION_MODEL_ADMITTED", phase="model_admitted")
    c.timeline.transition(thread_id=thread, expected_revision=1, checkpoint_id=thread+":recorded",
        occurred_at=NOW-timedelta(seconds=32), phase="model_recorded", status="completed",
        data=dict(identity, outcome="failed"), event_type="CONVERSATION_MODEL_RECORDED")
    row, = _read(c)
    assert row["status"] == "failed" and row["channel"] == "dashboard"
    assert row["question"] == row["answer"] == "" and source.text not in repr(row)
    journal.commit_reply(source, GroundedReply(source.conversation_id, source.message_id,
                         "Buiten geheugen", (), _stamp(30), "test"))
    assert not _read(c)
