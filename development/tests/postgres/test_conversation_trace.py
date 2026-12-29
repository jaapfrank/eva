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
    elif case == "other_chat":
        with pytest.raises(ValueError, match="Telegram provider receipt is invalid"):
            store.acknowledge_delivery(claimed, "telegram:102:160", now=NOW)
        # Older stores accepted any telegram: prefix. Recreate that historical
        # row below the current writer to keep testing the independent reader.
        thread = "telegram-inbound:150"
        store._timeline.transition(
            thread_id=thread, expected_revision=claimed.revision, checkpoint_id=thread + ":delivered",
            operation_id="telegram-update:150", occurred_at=NOW,
            data={"provider_message_id": "telegram:102:160", "update_id": 150},
            event_type="TELEGRAM_REPLY_DELIVERED", phase="reply_delivered", status="completed", retry_count=0,
        )
    else:
        store.acknowledge_delivery(claimed, "telegram:101:160", now=NOW)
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


def test_direct_tool_between_two_model_requests_in_one_second(selected_private_case, monkeypatch):
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.application import action_timing
    from eva.application.conversation import ConversationActionCall, ConversationTurn, LivingConversation
    from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
    from tests.application.test_reusable_bindings import FIRST

    c = selected_private_case
    doc = _seed(c, "direct", 10, FIRST, conversation=f"voice:room:{c.owner}")
    turn = ConversationTurn.private(doc.tenant_id, doc.installation_id, doc.principal_id,
        doc.conversation_id, doc.source_ref, FIRST, doc.occurred_at)
    ticks = iter(range(1, 7))

    class Clock:
        @staticmethod
        def now(tz):
            return NOW - timedelta(seconds=2) + timedelta(milliseconds=next(ticks) * 100)

    monkeypatch.setattr(action_timing, "datetime", Clock)
    journal = PostgresConversationJournal(c.engine, c.reader._scope)
    from tests.application.test_contact_model import IDENTITY, Model, Actions
    from tests.application.test_conversation import _Memory

    class DirectActions(Actions):
        def memory_query_hints(self, turn):
            return ()

    actions = DirectActions()
    monkeypatch.setattr(actions, "action_names", (SMART_HOME_LIVE.name,))
    call = ConversationActionCall("sensitive-call", SMART_HOME_LIVE.name,
                                  {"operation": "read_status", "target": "sensor.private_marker"})
    choices = iter((call, "Bron geraadpleegd."))
    flow = LivingConversation(_Memory(), Model(lambda *_: next(choices)), IDENTITY, actions)
    with journal.execution(turn):
        reply = flow.respond(turn, model_journal=journal)
        journal.commit_reply(turn, reply)
        assert journal.committed_reply(turn) == reply
    row, = _read(c)
    assert [(s["kind"], s["status"], s["index"]) for s in row["steps"]] == [
        ("model", "admitted", 1), ("model", "recorded", 1), ("tool", "proof_recorded", 1),
        ("model", "admitted", 2), ("model", "recorded", 2), ("reply", "reply_committed", 0)]
    assert [datetime.fromisoformat(s["at"]).microsecond for s in row["steps"]] == list(range(100000, 700000, 100000))
    assert [s.get("elapsed_ms") for s in row["steps"] if s["status"] == "recorded"] == [100, 100]
    step = row["steps"][2]
    assert step["action"] == call.name and "elapsed_ms" in step and step["elapsed_ms"] >= 0
    data = c.timeline.events("conversation:" + doc.source_ref)[-1].payload["data"]["action_timing"]
    assert all(value not in repr(data) + repr(row["steps"]) for value in (
        doc.principal_id, doc.source_ref, call.call_id, "sensor.private_marker", "read_status", FIRST, reply.text))
    assert _read(c) == [row]


def test_local_completion_never_duplicates_a_durable_step(selected_private_case, monkeypatch):
    import logging
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.application import action_timing
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationTurn, GroundedReply

    c = selected_private_case
    doc = _seed(c, "mixed", 30, "Controleer de bron.")
    turn = ConversationTurn.private(doc.tenant_id, doc.installation_id, doc.principal_id, doc.conversation_id,
                                    doc.source_ref, "Controleer de bron.", doc.occurred_at)
    _step(c, doc)
    _step(c, doc, index=4, start=29)
    journal = PostgresConversationJournal(c.engine, c.reader._scope)
    class Clock:
        @staticmethod
        def now(tz):
            return NOW - timedelta(seconds=1)
    monkeypatch.setattr(action_timing, "datetime", Clock)
    from eva.contracts.base import JsonValue
    outcomes: list[dict[str, JsonValue]] = [{"status": "verified"}, {"status": "verified", "result": {"ok": False}},
                                            {"status": "effect_unconfirmed"}, {"action_admitted": False}]
    with journal.execution(turn):
        for slot, data in enumerate(outcomes, start=1):
            call = ConversationActionCall("id", "custom_sensitive_name", {})
            action_timing.completed(logging.getLogger(), turn, ConversationActionReceipt(call, data), slot, 13)
        journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id, "Gereed.", (),
                                                 turn.occurred_at, "test"))
    assert not action_timing.reply_metadata(turn)
    row, = _read(c)
    assert [(s["index"], s["status"], s["action"]) for s in row["steps"] if "elapsed_ms" in s] == [
        (2, "failed", ""), (3, "needs_help", ""), (4, "rejected", "")]
    assert "custom_sensitive_name" not in repr(row)
    slots = [s["index"] for s in row["steps"] if s["kind"] == "tool"]
    assert slots == sorted(slots) and set(slots) == {1, 2, 3, 4, 5}


def test_direct_read_without_model_emits_one_fresh_step(selected_private_case, monkeypatch, tmp_path):
    from dataclasses import replace
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.application import action_timing
    from eva.application.conversation import ConversationTurn
    from tests.application.test_reusable_bindings import FIRST, AGAIN, sensor

    c = selected_private_case
    flow, provider, model, posts, rows = sensor(monkeypatch, tmp_path)
    assert provider._ha is not None
    provider._ha = replace(provider._ha, effects_enabled=False,
        effect_principal_sha256_allowlist=(sha256(str(c.owner).encode()).hexdigest(),))

    def source(name, text, delay):
        doc = _seed(c, name, delay, text)
        return ConversationTurn.private(doc.tenant_id, doc.installation_id, doc.principal_id,
            doc.conversation_id, doc.source_ref, text, doc.occurred_at)

    first = source("first", FIRST, 60)
    assert "1,25 kPa" in flow.respond(first).text
    model.calls.clear()
    rows[0]["state"] = "0.96"
    turn = source("again", AGAIN, 10)

    class Clock:
        @staticmethod
        def now(tz):
            return NOW - timedelta(seconds=1)

    monkeypatch.setattr(action_timing, "datetime", Clock)
    journal = PostgresConversationJournal(c.engine, c.reader._scope)
    with journal.execution(turn):
        reply = flow.respond(turn, model_journal=journal)
        journal.commit_reply(turn, reply)
    assert "0,96 kPa" in reply.text and not model.calls and not posts
    row = _read(c)[0]
    assert [(s["action"], s["status"]) for s in row["steps"]] == [
        ("control_or_read_smart_home", "proof_recorded"), ("", "reply_committed")]
    assert "elapsed_ms" in row["steps"][0] and not any(s["kind"] == "model" for s in row["steps"])


@pytest.mark.parametrize("channel,principal", [
    ("telegram:-101", "owner"), ("voice:room:other", "owner"), ("voice:private", "guest-room-visitor"),
    ("household:guest:example", "guest-room-visitor"), ("unbound", "owner"),
])
def test_unbound_or_shared_action_never_adds_metadata(channel, principal):
    import logging
    from eva.application import action_timing
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationTurn

    turn = ConversationTurn.private("tenant", "installation", principal, channel, "id", "Vraag", _stamp(10))
    receipt = ConversationActionReceipt(ConversationActionCall("id", "search_public_info", {}), {"status": "verified"})
    with action_timing.capture(turn):
        action_timing.completed(logging.getLogger(), turn, receipt, 1, 5)
        assert not action_timing.reply_metadata(turn)


@pytest.mark.parametrize("delay", [7, 35])
def test_actual_reply_time_controls_correction_and_preserves_receipt(selected_private_case, monkeypatch, delay):
    import logging
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.application import action_timing
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationTurn, GroundedReply
    from tests.postgres.test_outcome_practice import _replay

    c = selected_private_case
    doc = _seed(c, "original", 60, "Controleer de bron.")
    _step(c, doc, conflict=True)
    turn = ConversationTurn.private(doc.tenant_id, doc.installation_id, doc.principal_id, doc.conversation_id,
                                    doc.source_ref, "Controleer de bron.", doc.occurred_at)
    finished = NOW - timedelta(seconds=60-delay) + timedelta(milliseconds=375)

    class Clock:
        @staticmethod
        def now(tz):
            return finished

    monkeypatch.setattr(action_timing, "datetime", Clock)
    journal = PostgresConversationJournal(c.engine, c.reader._scope)
    reply = GroundedReply(turn.conversation_id, turn.message_id, "Bron geraadpleegd.", (), turn.occurred_at, "test")
    with journal.execution(turn):
        receipt = ConversationActionReceipt(ConversationActionCall("id", "discover_connector_tools", {}),
                                            {"durable": True, "status": "verified"})
        action_timing.completed(logging.getLogger(), turn, receipt, 1, 725)
        journal.commit_reply(turn, reply)
        assert journal.committed_reply(turn) == reply
    trace, = _read(c)
    assert [(s["status"], s["elapsed_ms"]) for s in trace["steps"] if "elapsed_ms" in s] == [("conflict", 725)]
    assert datetime.fromisoformat(trace["steps"][-1]["at"]) == finished
    _seed(c, "correction", 30, "Dat klopt niet.")
    first, *flags = _replay(c)
    assert first["task_outcome"] == "reply_committed" and first["outcome"] == "step_failed"
    assert [(f["signal"], f["elapsed_ms"]) for f in flags] == ([("correction", 7375)] if delay == 7 else [])
