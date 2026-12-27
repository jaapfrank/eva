"""Private correction replay needs the original adjacent exchange, not any old reply."""
from datetime import timedelta
import hashlib

import pytest

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.application.outcome_learning import Case
from eva.bootstrap.outcome_replay import _clarifications, _private_sources
from tests.postgres.test_people_memory_overview import (
    NOW, people_memory_engine, selected_private_case,  # noqa: F401
)
from tests.postgres.test_preference_sources import _seed, _stamp
from tests.postgres.test_recent_private_exchanges import seed


def _replay(case, *, telegram=True):
    owner = PostgresOwnerInitiatives(case.engine, tenant_id=case.query.tenant_id,
        installation_id=case.query.installation_id, owner=case.owner, binding=case.binding,
        authority_scope=case.authority)
    principals = {str(case.owner)}
    if telegram:
        principals.add("telegram:101")
    with case.engine.begin() as conn:
        owner._authorize(conn, NOW)
        private = _private_sources(conn, owner, principals, NOW)
        return _clarifications(conn, owner, principals, NOW, private)


def test_later_signal_tied_to_previous_reply_on_the_same_channel(selected_private_case):
    c = selected_private_case
    _seed(c, "question", 140, "Vat het verslag samen.", "Een lang verhaal.", delay=0)
    _seed(c, "other", 120, "Ander doel", "Een andere uitleg.", principal="telegram:101", conversation="telegram:101")
    _seed(c, "follow", 40, "Dat is me te lang.", "De kern.", delay=0)
    _seed(c, "other-follow", 20, "Dat klopt niet.", principal="telegram:101", conversation="telegram:101")
    assert _replay(c) == [Case("clarification", True, ("dispute",)), Case("clarification", True, ("adjustment",))]
    assert _replay(c, telegram=False) == [Case("clarification", True, ("adjustment",))]


@pytest.mark.parametrize("gap", ["silent", "unanswered", "erased", "forgotten", "not_direct",
                                 "expired", "equal", "delayed_answer"])
def test_do_not_skip_over_newer_unavailable_context(selected_private_case, gap):
    c = selected_private_case
    _seed(c, "old", 140, "Eerdere vraag", "Eerder antwoord")
    if gap == "unanswered":
        _seed(c, "later", 120, "Een nieuwe vraag")
    elif gap == "equal":
        _seed(c, "later", 30, "Andere vraag", "Gelijktijdig antwoord", delay=0)
    elif gap == "delayed_answer":
        _seed(c, "parallel", 125, "Trage vraag", "Te late reactie", delay=35)
        _seed(c, "later", 120, "Andere vraag", "Intussen beantwoord")
    else:
        changes = {}
        if gap == "not_direct":
            changes["trust"] = "model_inference_unconfirmed"
        if gap == "expired":
            changes["retention_until"] = _stamp(10)
        doc = _seed(c, "later", 120, "Andere vraag", "Reactie", silent=gap == "silent", **changes)
        if gap == "erased":
            PostgresConversationJournal(c.engine, c.reader._scope).erase_message_content(
                principal_id=doc.principal_id, message_id=doc.source_ref,
                operation_sha256="a3" * 32, erased_at=NOW)
        if gap == "forgotten":
            c.outbox.erase_content(principal_sha256=hashlib.sha256(doc.principal_id.encode()).hexdigest(),
                                   document_id=doc.document_id, operation_sha256="b4" * 32, erased_at=NOW)
    _seed(c, "follow", 30, "Ik bedoelde de andere.")
    assert _replay(c) == []


@pytest.mark.parametrize("change", [
    {"reply_context_sha256": "a" * 64}, {"media_context_sha256": "b" * 64},
    {"observation_binding": {"source_ref": "foto"}}, {"origin": "eva_initiative"},
    {"project_id": "project"}, {"content_erasure": {"state": "erased"}},
    {"content_compaction": {"state": "compacted"}}, {"message_id": "not-the-source"},
])
def test_quoted_or_invalid_correction_never_learns(selected_private_case, change):
    c = selected_private_case
    _seed(c, "original", 120, "Eerste vraag", "Eerste antwoord")
    text = "Het mag wel wat korter."
    seed(c, "later", seconds=70, content="Gebruiker (directe bron): " + text,
         ingress_changes={"text": text, **change})
    assert not _replay(c)


@pytest.mark.parametrize("conversation", ["household:guest:one", "initiative-task:one", "telegram:-109", "other"])
def test_unsupported_channel_does_not_supply_correction_pairs(selected_private_case, conversation):
    c = selected_private_case
    _seed(c, "question", 100, "Vraag", "Antwoord", conversation=conversation)
    _seed(c, "follow", 60, "Het mag wel wat korter.", conversation=conversation)
    assert not _replay(c)


@pytest.mark.parametrize("change", ["wrong_id", "hash", "expired", "too_late"])
def test_answer_needs_its_own_intact_thread_and_timing(selected_private_case, change):
    c = selected_private_case
    doc = _seed(c, "question", 1100, "Een vraag")
    thread = "conversation:" + doc.source_ref
    state = c.timeline.load(thread)
    data = {"kind": "conversation_reply", "conversation_id": doc.conversation_id,
            "message_id": "unrelated" if change == "wrong_id" else doc.source_ref,
            "principal_id": doc.principal_id, "text": "Eigen antwoord",
            "text_sha256": hashlib.sha256(b"Eigen antwoord").hexdigest() if change != "hash" else "0" * 64}
    at = NOW - timedelta(seconds=951 if change == "expired" else 20 if change == "too_late" else 60)
    c.timeline.transition(thread_id=thread, expected_revision=state.revision, checkpoint_id=thread + ":reply",
                          phase="reply_committed", status="completed", event_type="REPLY_COMMITTED",
                          occurred_at=at, data=data)
    _seed(c, "follow", 50, "Dat is me te veel.")
    assert not _replay(c)

@pytest.mark.parametrize("change", ["text", "trust", "mode", "evidence", "unmatched_time"])
def test_only_the_direct_exchange_can_prove_the_correction(selected_private_case, change):
    c = selected_private_case
    _seed(c, "original", 120, "Een vraag", "Een lang antwoord")
    text = "Dat is me te lang."
    fields: dict[str, object] = {"content": "Gebruiker (directe bron): " + text}
    if change == "text":
        fields["content"] = "Gebruiker (directe bron): " + text + " Extra aanname."
    elif change == "trust":
        fields["trust"] = "model_inference_unconfirmed"
    elif change == "mode":
        fields["retention_mode"] = "immediate"
    elif change == "evidence":
        fields["evidence_ref"] = "delegated-work-result:fake"
    else:
        fields["ingress_at"] = NOW - timedelta(seconds=62)
    seed(c, "correction", seconds=60, ingress_changes={"text": text}, **fields)
    assert not _replay(c)


def test_same_private_owner_other_channel_is_never_the_previous_reply(selected_private_case):
    c = selected_private_case
    _seed(c, "first", 120, "Een vraag", "Een antwoord", conversation="voice:elsewhere")
    _seed(c, "follow", 50, "Dat is me te veel.")
    assert not _replay(c)


def test_previous_answer_at_the_fifteen_minute_boundary_is_still_eligible(selected_private_case):
    c = selected_private_case
    _seed(c, "first", 960, "Een vraag", "Een antwoord", delay=10)
    _seed(c, "follow", 50, "Dat is me te veel.")
    assert _replay(c) == [Case("clarification", True, ("adjustment",))]
