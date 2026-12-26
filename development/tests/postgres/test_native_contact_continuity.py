"""Private reply context from a real synthetic native parent, queue and result."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa

from eva.adapters.postgres.current_catalog import delegated_work_runs
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.application.conversation import ConversationTurn
from eva.bootstrap import family_life as family
from eva.contracts.canonical_json import canonical_sha256
from tests.postgres.test_native_initiative_digital_work import native_digital, admitted, started, result
from tests.support.native_initiative import costless_native, NOW

TEXT = "Zal ik de uitnodiging inkorten?"
WORK = "Uitnodiging voor zaterdag. " * 175 + "Tot aan het plein."


@pytest.fixture
def contact(native_digital, monkeypatch, tmp_path):
    f = native_digital
    _, work = admitted(f)
    call = started(f, work)
    output = result(call, WORK)
    f.store.record_success(call, output, now=NOW)
    owner = str(f.control._owner)
    ref = {"work_id": work.spec.work_id, "spec_sha256": work.spec.sha256,
           "result_sha256": canonical_sha256(output.model_dump(mode="json"))}
    at = NOW + timedelta(minutes=2)
    state = SimpleNamespace(guest=False, allowed=True, now=at + timedelta(minutes=1), fixture=f,
        delivery=(at, TEXT, {"native_completion_source": ref, "native_contact_destination": "telegram:123"}), ref=ref,
        member=(tmp_path, owner, "F", "telegram:123", str(f.control._binding)),
        _initiative_authority=Mock(return_value=f.auth), _initiative_source_outcomes=Mock())
    state._private_followup_store = SimpleNamespace(
        delivered_contact=lambda principal, now: state.delivery if principal == owner else None,
        private_contact_allowed=lambda: state.allowed)
    state.turn = ConversationTurn.private(f.claim.tenant_id, f.claim.installation_id,
        owner, "telegram:123", "test", "Ja, korter graag", state.now.strftime("%Y-%m-%dT%H:%M:%SZ"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now

    monkeypatch.setattr(family, "datetime", Clock)
    monkeypatch.setattr(family, "_member", lambda *args: state.member)
    monkeypatch.setattr(family, "_facts", lambda *args, ids: ({}, []))
    monkeypatch.setattr(family, "add_personal_day", lambda r, m, t, recent, *args: recent)
    monkeypatch.setattr("eva.bootstrap.school_day.day_facts", lambda *args: None)
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: state.guest)
    monkeypatch.setattr(family, "private_initiative_day_context", lambda *a, **k: pytest.fail("unrelated day read"))
    return state


def prior(state, recent=()):
    messages = family.with_family_context(state, state.turn, recent)
    return tuple(m for m in messages if m.role == family._SENT)


def test_native_continuity_rejoins_only_delivered_output_without_rerunning_work(contact):
    f = contact.fixture
    before = f.auth.timeline.events(f.claim.thread_id)
    message, = prior(contact)
    assert message.text.startswith(TEXT) and WORK in message.text and "geen opdracht" in message.text
    assert message.occurred_at == contact.delivery[0].strftime("%Y-%m-%dT%H:%M:%SZ")
    assert contact.ref["work_id"] not in message.text
    assert prior(contact, (message,)) == (message,)
    assert before == f.auth.timeline.events(f.claim.thread_id)
    contact._initiative_source_outcomes.assert_not_called()
    contact.guest = True
    assert prior(contact, (message,)) == ()
    contact.guest = False
    contact.allowed = False
    assert prior(contact, (message,)) == ()


def test_native_continuity_rejects_mismatches_and_expired_receipts(contact):
    for key in ("work_id", "spec_sha256", "result_sha256"):
        expected = contact.ref[key]
        contact.ref[key] = ("work:eva-initiative:" if key == "work_id" else "") + "f" * 64
        assert prior(contact) == ()
        contact.ref[key] = expected
    original = contact.delivery
    contact._initiative_authority.reset_mock()
    for payload in ({"native_completion_source": contact.ref},
                    {**original[2], "native_contact_destination": "telegram:124"}):
        contact.delivery = (*original[:2], payload)
        assert prior(contact) == ()
    contact._initiative_authority.assert_not_called()
    for at in (NOW - timedelta(seconds=1), contact.now + timedelta(seconds=1)):
        contact.delivery = (at, *original[1:])
        assert prior(contact) == ()
    contact.delivery = original
    contact.now += timedelta(hours=24)
    assert prior(contact) == ()
    contact.now = NOW + timedelta(minutes=3)
    contact.member = (*contact.member[:-1], "replaced")
    assert prior(contact) == ()
    contact.delivery = None
    contact._initiative_authority.reset_mock()
    assert prior(contact) == ()
    contact._initiative_authority.assert_not_called()


def test_research_contact_requires_the_same_retained_evidence(contact):
    read = contact._initiative_source_outcomes
    contact.ref["research_evidence_sha256"] = None
    assert prior(contact) == ()
    read.assert_not_called()
    contact.ref["research_evidence_sha256"] = "e" * 64
    read.return_value = ({**contact.ref, "research_evidence_sha256": "f" * 64},)
    assert prior(contact) == ()
    read.assert_called_once_with(now=contact.now, work_id=contact.ref["work_id"])
    read.return_value = (dict(contact.ref),)
    assert WORK in prior(contact)[0].text


@pytest.mark.parametrize("reason", ["stop", "followup_stop", "missing", "expired"])
def test_native_contact_drops_stale_projection_after_stop_or_source_loss(contact, reason):
    f = contact.fixture
    previous = prior(contact)
    assert len(previous) == 1
    if reason == "stop":
        from eva.adapters.postgres.initiative_execution import execution_turn
        PostgresConversationJournal(f.control._engine, f.control._scope).request_turn_stop(execution_turn(f.claim))
    elif reason == "followup_stop":
        thread = f.claim.thread_id
        f.auth.timeline.transition(thread_id=thread, expected_revision=f.auth.timeline.load(thread).revision,
            checkpoint_id=thread + ":stop", occurred_at=contact.now, phase="initiative_completed",
            status="completed", event_type="PERSONAL_INITIATIVE_FOLLOWUP_STOPPED",
            data={"intent_id": f.claim.intent_id, "owner_principal_id": contact.member[1]})
    else:
        statement = (sa.delete(delegated_work_runs) if reason == "missing" else
                     sa.update(delegated_work_runs).values(retention_until=contact.now))
        with f.control._engine.begin() as conn:
            conn.execute(statement.where(delegated_work_runs.c.tenant_id == f.store.scope.tenant_id,
                delegated_work_runs.c.installation_id == f.store.scope.installation_id,
                delegated_work_runs.c.work_id == contact.ref["work_id"]))
    assert prior(contact, previous) == ()
