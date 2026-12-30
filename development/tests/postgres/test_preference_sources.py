"""Private preference evidence from real PostgreSQL events, no model or external effect."""
from dataclasses import replace
from datetime import timedelta
import hashlib
from time import perf_counter

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.current_catalog import metadata
from eva.adapters.postgres.preference_sources import preference_sources
from eva.application.conversation import ConversationTurn, GroundedReply
from eva.application.people_memory_overview import PeopleMemoryOverviewError
from tests.postgres.test_people_memory_overview import (
    NOW, people_memory_engine, selected_private_case,  # noqa: F401
)
from tests.postgres.test_recent_private_exchanges import seed


def _stamp(seconds):
    return (NOW - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _turn(case):
    return ConversationTurn.private(case.query.tenant_id, case.query.installation_id,
        str(case.owner), f"dashboard:{case.binding}", "next", "En nu?", _stamp(0))


def _seed(case, name, seconds, text, reply=None, *, delay=1, silent=False, **kwargs):
    doc = seed(case, name, seconds=seconds, content="Gebruiker (directe bron): " + text,
               ingress_changes={"text": text}, **kwargs)
    if reply is not None:
        source = ConversationTurn.private(doc.tenant_id, doc.installation_id, doc.principal_id,
            doc.conversation_id, doc.source_ref, text, doc.occurred_at)
        PostgresConversationJournal(case.engine, case.reader._scope).commit_reply(source, GroundedReply(
            doc.conversation_id, doc.source_ref, reply, (), _stamp(seconds-delay), "test",
            response_mode="silent" if silent else "reply"))
    return doc


def test_private_history_includes_bound_answers_and_switches_channels(selected_private_case):
    c = selected_private_case
    t = _turn(c)
    telegram = _seed(c, "telegram", 120000, "Iets zachter.", "Zo?", conversation="telegram:101",
                     principal="telegram:101")
    voice = _seed(c, "voice", 100, "Zo is het fijn.", "Goed.", conversation="voice:private")
    _seed(c, "dashboard", 50, "Wat korter.", "Stil", silent=True)
    _seed(c, "current", 0, "Dit nog niet")
    _seed(c, "future", -5, "Dit zeker niet")
    _seed(c, "old", 14 * 86400 + 1, "Verlopen")
    rows = preference_sources(c.reader, t, now=NOW)
    assert [r.text for r in rows] == ["Iets zachter.", "Zo is het fijn.", "Wat korter."]
    assert [r.reply for r in rows] == ["Zo?", "Goed.", None]
    assert [r.message_id for r in rows[:2]] == [telegram.source_ref, voice.source_ref]
    assert rows[0].channel == "telegram:101" and rows[0].replied_at == rows[0].at + timedelta(seconds=1)
    assert rows[2].replied_at is None
    assert [r.principal_id for r in rows] == ["telegram:101", str(c.owner), str(c.owner)]
    query = replace(c.query, query_purpose="conversation_reply", conversation_id=t.conversation_id,
                    project_id=None, scope={"kind": "person", "principal_id": t.principal_id})
    assert preference_sources(c.reader, query, now=NOW) == rows
    assert not preference_sources(c.reader, replace(query, subject_ids=("other",)), now=NOW)
    assert not preference_sources(c.reader, replace(query, allowed_privacy_classes=("public",)), now=NOW)
    assert not preference_sources(c.reader, replace(query, scope={"observation_binding_sha256": "a"*64}), now=NOW)
    delayed = replace(t, occurred_at=_stamp(99))
    latest = preference_sources(c.reader, delayed, now=NOW)[-1]
    assert latest.message_id == voice.source_ref and latest.reply is None and latest.replied_at is None


def test_missing_erased_and_untrusted_turns_leave_a_gap(selected_private_case):
    c = selected_private_case
    _seed(c, "original", 600, "Wat zachter.", "Is het zo goed?")
    dropped = _seed(c, "forgotten", 550, "Andere vraag.", "Ander antwoord.")
    c.outbox.erase_content(principal_sha256=hashlib.sha256(str(c.owner).encode()).hexdigest(),
        document_id=dropped.document_id, operation_sha256="ef" * 32, erased_at=NOW)
    _seed(c, "expired", 500, "Verlopen.", retention_until=_stamp(10))
    seed(c, "mismatch", seconds=480, content="Gebruiker (directe bron): niet het origineel")
    seed(c, "erased", seconds=460, ingress_changes={"content_erasure": {"state": "erased"}, "text": None})
    seed(c, "model", seconds=440, trust="model_inference_unconfirmed")
    missing = replace(_turn(c), message_id="interrupted", occurred_at=_stamp(420))
    PostgresConversationJournal(c.engine, c.reader._scope).admit(missing)
    _seed(c, "latest", 45, "Ja, precies.")
    rows = preference_sources(c.reader, _turn(c), now=NOW)
    assert [r.text for r in rows] == ["Wat zachter.", *([None] * 6), "Ja, precies."]
    assert all(r.reply is None and r.replied_at is None for r in rows[1:])


def test_journal_erasure_breaks_the_pair_even_if_outbox_still_has_the_text(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "remove", 40, "Een andere keuze.", "Wat vind je hiervan?")
    _seed(c, "after", 10, "Ja, precies.")
    assert preference_sources(c.reader, _turn(c), now=NOW)[0].reply == "Wat vind je hiervan?"
    PostgresConversationJournal(c.engine, c.reader._scope).erase_message_content(
        principal_id=doc.principal_id, message_id=doc.source_ref, operation_sha256="a3" * 32, erased_at=NOW)
    gap, after = preference_sources(c.reader, _turn(c), now=NOW)
    assert gap.message_id == doc.source_ref and gap.text is gap.reply is gap.replied_at is None
    assert after.text == "Ja, precies."


def test_simultaneous_ingresses_do_not_imply_an_order(selected_private_case):
    c = selected_private_case
    _seed(c, "a", 70, "Ik bedoelde iets anders.", "Zo wel?")
    _seed(c, "b", 70, "Eerdere zin.", "Deze dan?")
    _seed(c, "answer", 60, "Prima.")
    rows = preference_sources(c.reader, _turn(c), now=NOW)
    assert [r.text for r in rows] == [None, None, "Prima."]
    assert all(r.reply is None for r in rows)


@pytest.mark.parametrize(("phase", "event_type", "status"), [
    ("memory_not_selected", "MEMORY_RETAIN_NOT_SELECTED", "completed"),
    ("memory_needs_help", "MEMORY_RETAIN_NEEDS_HELP", "needs_help"),
])
def test_an_unextracted_answer_remains_direct_testimony(selected_private_case, phase, event_type, status):
    c = selected_private_case
    doc = _seed(c, "brief", 20, "Ja, precies.")
    timeline = c.outbox._timeline
    state = timeline.load(c.outbox._thread_id(doc.document_id))
    timeline.transition(thread_id=state.thread_id, expected_revision=state.revision,
                        checkpoint_id=state.thread_id + ":check", operation_id=state.operation_id,
                        occurred_at=NOW, data={"reason": "synthetic retention result"},
                        event_type=event_type, phase=phase, status=status)
    row, = preference_sources(c.reader, _turn(c), now=NOW)
    assert row.text == "Ja, precies." and row.message_id == doc.source_ref


def test_current_authority_excludes_other_people_guests_projects_and_revoked_aliases(selected_private_case):
    c = selected_private_case
    t = _turn(c)
    _seed(c, "other", 60, "Verkeerde persoon.", principal="someone-else")
    _seed(c, "private", 50, "Mijn voorkeur.")
    _seed(c, "project", 40, "Ander project.", project="private")
    _seed(c, "wrong", 30, "Verkeerd kanaal.", principal="telegram:101", conversation="telegram:202")
    _seed(c, "telegram", 20, "Andere dag.", principal="telegram:101", conversation="telegram:101")
    for destination in ("household:guest:one", "initiative-task:1", "telegram:-234", "unknown"):
        assert not preference_sources(c.reader, replace(t, conversation_id=destination), now=NOW)
    assert not preference_sources(c.reader, replace(t, project_id="project"), now=NOW)
    assert not preference_sources(c.reader, replace(t, installation_id="other"), now=NOW)
    alias = ConversationTurn.private(t.tenant_id, t.installation_id, "telegram:101", "telegram:101",
                                     t.message_id, t.text, t.occurred_at)
    assert [r.text for r in preference_sources(c.reader, alias, now=NOW)] == ["Mijn voorkeur.", "Andere dag."]
    c.reader._bindings = None
    assert not preference_sources(c.reader, alias, now=NOW)
    assert [r.text for r in preference_sources(c.reader, t, now=NOW)] == ["Mijn voorkeur."]
    bindings = metadata.tables["eva_core.principal_bindings"]
    with c.engine.begin() as conn:
        conn.execute(sa.update(bindings).where(bindings.c.tenant_id == c.authority.tenant_id,
            bindings.c.principal_binding_id == c.binding).values(status="revoked"))
    with pytest.raises(PeopleMemoryOverviewError, match="binding is not current"):
        preference_sources(c.reader, t, now=NOW)


def test_64_ingresses_bounded_bulk_read(selected_private_case, record_property):
    c = selected_private_case
    for i in range(1, 68):
        _seed(c, str(i), i, f"Bron {i}.", "Antwoord.", delay=0)
    selects = []

    def statement(conn, cursor, statement, params, context, many):
        if statement.startswith("SELECT ") and "eva_core." in statement:
            selects.append(statement)

    event.listen(c.engine, "before_cursor_execute", statement)
    try:
        started = perf_counter()
        rows = preference_sources(c.reader, _turn(c), now=NOW)
        record_property("window_ms", (perf_counter() - started) * 1000)
    finally:
        event.remove(c.engine, "before_cursor_execute", statement)
    assert len(selects) == 4
    assert len(rows) == 64 and rows[0].text == "Bron 64." and rows[-1].text == "Bron 1."
    assert all(row.reply == "Antwoord." for row in rows)


@pytest.mark.parametrize("change", ["withdraw", "erase"])
def test_private_sources_reach_model_and_stop_after_change(selected_private_case, monkeypatch, change):
    """The actual host resolver feeds a fresh model context without semantic or model requests."""
    from datetime import datetime
    from types import SimpleNamespace
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from eva.adapters.postgres import preference_sources as adapter
    from eva.adapters.projection.hindsight import HindsightMemoryEngine
    from eva.application.conversation import LivingConversation
    from eva.bootstrap import private_conversation_resources as composition
    from tests.application.test_contact_model import Model

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    c = selected_private_case
    monkeypatch.setattr(composition, "datetime", Clock)
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    settings = SimpleNamespace(
        background_principal_id=str(c.owner), dashboard_principal_binding_id=str(c.binding),
        dashboard_tenant_id=str(c.authority.tenant_id), dashboard_installation_id=str(c.authority.installation_id),
        background_tenant_id=c.query.tenant_id, background_installation_id=c.query.installation_id,
        telegram_principal_bindings_file=None, hindsight_url="http://127.0.0.1:1",
        hindsight_bank_namespace="eva2", hindsight_recall_budget="low", hindsight_recall_max_tokens=2048,
        hindsight_recall_node_budget=40, identity_name="Eva", identity_description="Huisgenoot.",
    )
    reuse = []

    def observe(reader, query, *, now, for_reuse=False):
        reuse.append(for_reuse)
        return preference_sources(reader, query, now=now, for_reuse=for_reuse)

    monkeypatch.setattr(adapter, "preference_sources", observe)
    memory, identity = composition.build_private_conversation_resources(
        settings, c.engine, group_consent=None, household_voice=None, identity_pack=None)
    assert isinstance(memory, HindsightMemoryEngine)
    contact = Model(lambda *_: "Samengevat.")
    conversation = LivingConversation(memory, contact, identity, contact_model=contact)
    goal = "Vat het verslag samen"
    corrected = None
    for session in (2, 1):
        for i, (text, reply) in enumerate((
            (goal, "Een uitgebreide samenvatting."), ("Dat is me te lang.", "De kern in één zin."),
            ("Zo is het goed.", "Fijn."),
        )):
            doc = _seed(c, f"source-{session}-{i}", session * 3600 - i * 30, text, reply,
                        conversation=f"voice:session-{session}")
            if i == 1:
                corrected = doc
    turn = replace(_turn(c), text=goal, occurred_at=_stamp(180))
    conversation.respond(turn)
    first = contact.calls[-1][0][2]
    assert first.preference_hint and "te lang" in first.preference_hint
    assert "geen toestemming" in first.preference_hint and first.confirmed_facts == ()
    renderer = object.__new__(PydanticConversationModel)
    assert "te lang" in renderer._instructions(identity, first, (), private_dialogue=True)
    if change == "withdraw":
        _seed(c, "removed", 120, "Vergeet die voorkeur.", "Begrepen.")
    else:
        assert corrected is not None
        c.outbox.erase_content(principal_sha256=hashlib.sha256(str(c.owner).encode()).hexdigest(),
            document_id=corrected.document_id, operation_sha256="b4" * 32, erased_at=NOW)
    conversation.respond(replace(turn, message_id="next-after-change", occurred_at=_stamp(0)))
    refreshed = contact.calls[-1][0][2]
    assert refreshed.preference_hint is None
    assert "te lang" not in renderer._instructions(identity, refreshed, (), private_dialogue=True)
    assert reuse == [True, True]


def test_no_matching_feedback_reads_only_candidate_text(selected_private_case):
    c = selected_private_case
    _seed(c, "other", 60, "Oud verzoek", "Antwoord.")
    statements = []

    def statement(conn, cursor, sql, params, context, many):
        if sql.startswith("SELECT ") and "eva_core.operational_events" in sql:
            statements.append(sql)

    event.listen(c.engine, "before_cursor_execute", statement)
    try:
        assert not preference_sources(c.reader, _turn(c), now=NOW, for_reuse=True)
    finally:
        event.remove(c.engine, "before_cursor_execute", statement)
    assert len(statements) == 1
    assert "payload_sha256" not in statements[0]


def test_empty_learning_check_keeps_authority_without_reading_history(selected_private_case):
    c = selected_private_case
    statements = []

    def statement(conn, cursor, sql, params, context, many):
        if sql.startswith("SELECT ") and "eva_core." in sql:
            statements.append(sql)

    event.listen(c.engine, "before_cursor_execute", statement)
    try:
        c.reader.require_learning_query(c.query, now=NOW)
    finally:
        event.remove(c.engine, "before_cursor_execute", statement)
    assert len(statements) == 1 and "principal_bindings" in statements[0]
    bindings = metadata.tables["eva_core.principal_bindings"]
    with c.engine.begin() as conn:
        conn.execute(sa.update(bindings).where(bindings.c.tenant_id == c.authority.tenant_id,
            bindings.c.principal_binding_id == c.binding).values(status="revoked"))
    with pytest.raises(PeopleMemoryOverviewError, match="binding is not current"):
        c.reader.require_learning_query(c.query, now=NOW)
