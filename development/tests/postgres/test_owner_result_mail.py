"""Private digital work, durable owner delivery and a simulated AgentMail transport."""
from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_scheduled_failure_return import database as delegated_engine
from tests.postgres.test_delegated_work_store import (
    _id,
    _seed_authority,
    _usage,
    principal_bindings,
)

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import (
    AgentMailAcceptance,
    AgentMailSendAdapter,
    AgentMailRejected, AgentMailSubmissionUncertain,
)
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.postgres.owner_result_mail import OwnerResultMail
from eva.adapters.postgres.work_source_retention import retained_source_guard
from eva.application.conversation import ConversationTurn, GroundedReply
from eva.application.telegram_ingress import (
    TelegramPrincipalBinding,
    TelegramPrincipalBindings,
)
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.delegated_work_delivery import private_destination_loader
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
from eva.providers import owner_result_mail

REQUEST = "Onderzoek het aanbod van vouwlampen en mail mij het resultaat."
TASK = "Vergelijk drie fictieve vouwlampen. Mail het resultaat aan de eigenaar."
ANSWER = "Lamp C vouwt het kleinst op. De andere twee hebben een langere kabel."
RECIPIENT = "owner@example.invalid"


class _Work:
    """One isolated installation and one saved owner request. Reopen without any in-memory work state."""

    def __init__(self, engine, label, *, telegram=False, text=REQUEST):
        self.engine = engine
        self.scope, _, self.binding = _seed_authority(engine, label)
        self.owner = _id(label, "principal")
        self.bindings = TelegramPrincipalBindings((
            TelegramPrincipalBinding(42, str(self.owner), ("42",), str(self.binding)),
        ))
        self.clock = NOW
        file = "bootstrap/delegated_digital_runner.py"
        digest = hashlib.sha256((Path(__file__).resolve().parents[3] / "src/eva" / file).read_bytes()).hexdigest()
        self.profile = DelegatedDigitalProfile("model:controlled", "a" * 64, "b" * 64,
            ("discover_connector_tools", "use_connector_tool"), ((file, digest),))
        self.turn = ConversationTurn.private("tenant:" + label, "installation:" + label,
            "telegram:42" if telegram else str(self.owner),
            "telegram:42" if telegram else "dashboard:" + str(self.binding),
            "telegram:42:1" if telegram else "dashboard:source", text, NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.journal = PostgresConversationJournal(engine, self.scope)
        self.journal.admit(self.turn)
        self.service = self.reopen()
        self.store = self.service.store
        admission = self.admit()
        assert admission["created"] is True
        self.work_id = admission["work"]["work_id"]
        self.spec = self.store.load(self.work_id, **self.service._owner).spec
        self.journal.commit_reply(self.turn, GroundedReply(self.turn.conversation_id, self.turn.message_id,
            "Ik zoek het uit.", (), self.turn.occurred_at, "controlled-contact"))
        with retained_source_guard(self.service, self.spec) as source:
            assert source == self.turn

    def reopen(self):
        destination = private_destination_loader(owner_principal_id=self.owner,
            principal_binding_id=self.binding, bindings_loader=lambda: self.bindings)
        return DelegatedWorkOwnerService(PostgresDelegatedWorkStore(self.engine, self.scope),
            owner_principal_id=self.owner, principal_binding_id=self.binding,
            clock=lambda: self.clock, digital_profile=self.profile,
            private_bridge_principal_loader=lambda: self.bindings.private_bridge_principal(
                principal_id=str(self.owner), principal_binding_id=self.binding),
            delivery_destination_loader=destination)

    def admit(self):
        return self.service.execute("digital", self.turn, task=TASK, request_key="fixture:one")

    def tick(self):
        self.clock += timedelta(seconds=1)
        return self.clock

    def finish(self, *, failure=False, verify=False):
        claim = self.store.claim_next(worker_id="worker:fixture", release=self.profile.release, now=self.tick())
        assert claim is not None and claim.work_id == self.work_id
        call = self.store.start_call(claim, now=self.tick())
        assert call is not None
        if failure:
            self.store.record_failure(call, usage=_usage(), error_code="provider_transient",
                error_fingerprint="e" * 64, ambiguous=False, now=self.tick())
            return
        result = DelegatedDigitalWorkResult.from_payload({
            "contract": "DelegatedDigitalWorkResult/v4", "schema_version": 4,
            "work_id": self.work_id, "call_id": call.call_id, "output": ANSWER,
            "output_sha256": hashlib.sha256(ANSWER.encode()).hexdigest(), "spec_sha256": self.spec.sha256,
            "usage": _usage().to_payload(), "completed_at": self.tick().strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        saved = self.store.record_success(call, result, now=self.clock)
        assert saved.state == "succeeded" and saved.result == result
        if verify:
            verified = self.store.verify_result(self.work_id, now=self.tick(), **self.service._owner)
            assert verified.state == "verified" and verified.result == result


def _check_success(engine, submit, *, telegram):
    work = _Work(engine, "mail-telegram" if telegram else "mail-dashboard", telegram=telegram)
    worker = OwnerResultMail(work.service)
    assert worker.status(work.work_id) == "pending"
    assert worker.run_once() == "idle"
    submit.assert_not_called()
    replay = work.admit()
    assert replay["created"] is False and replay["work"]["work_id"] == work.work_id
    work.finish(verify=telegram)
    engine.dispose()
    workers = [OwnerResultMail(work.reopen()) for _ in range(2)]
    barrier = Barrier(2, timeout=10)

    def send(worker):
        barrier.wait()
        return worker.run_once()

    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(send, workers))
    assert states.count("accepted") == 1 and set(states) <= {"idle", "busy", "accepted"}
    again = OwnerResultMail(work.reopen())
    assert again.run_once() == "idle" and again.status(work.work_id) == "accepted"
    submit.assert_called_once()
    adapter, mail, key = submit.call_args.args
    assert adapter.inbox_id == "eva@example.invalid" and isinstance(key, UUID)
    assert mail.recipient == RECIPIENT and ANSWER in mail.text
    assert TASK not in mail.text and REQUEST not in mail.text


def _check_blocked(engine, config, submit, reason):
    work = _Work(engine, "mail-" + reason)
    worker = OwnerResultMail(work.service)
    assert worker.status(work.work_id) == "pending"
    if reason == "stopped":
        work.service.execute("stop", work.turn, work_id=work.work_id, request_key="fixture:stop")
    else:
        work.finish(failure=reason == "failed")
    if reason == "erased":
        receipt = work.journal.erase_message_content(principal_id=work.turn.principal_id,
            message_id=work.turn.message_id, operation_sha256="e" * 64, erased_at=work.tick())
        assert receipt.redacted_event_count == 2
    elif reason == "binding":
        with engine.begin() as conn:
            assert conn.execute(sa.update(principal_bindings).where(
                principal_bindings.c.tenant_id == work.scope.tenant_id,
                principal_bindings.c.principal_binding_id == work.binding,
            ).values(status="revoked")).rowcount == 1
    elif reason == "revoked":
        config[0] = None
    elif reason == "recipient":
        config[0] = replace(config[0], recipient="someone-else@example.invalid")
    elif reason == "mandate":
        config[0] = replace(config[0], mandate_id=str(UUID(int=2)))
    elif reason == "sender":
        config[0] = replace(config[0], config=replace(config[0].config, inbox_id="other@example.invalid"))
    assert worker.run_once() == "blocked", reason
    assert worker.status(work.work_id) == "blocked", reason
    assert OwnerResultMail(work.service).run_once() == "idle", reason
    submit.assert_not_called()


def _check_claim_crash(engine, submit):
    class WorkerCrash(BaseException):
        """Simulated process exit before provider acceptance was recorded."""

    work = _Work(engine, "mail-crash")
    work.finish()
    worker = OwnerResultMail(work.service)
    submit.side_effect = WorkerCrash()
    with pytest.raises(WorkerCrash):
        worker.run_once()
    submit.assert_called_once()
    submit.side_effect = None
    engine.dispose()
    restarted = OwnerResultMail(work.reopen())
    assert restarted.status(work.work_id) == "submitting"
    assert restarted.run_once() in {"idle", "busy"}
    work.clock += timedelta(minutes=3)
    assert restarted.run_once() == "uncertain"
    assert restarted.status(work.work_id) == "uncertain"
    assert OwnerResultMail(work.reopen()).run_once() == "idle"
    submit.assert_called_once()


def _check_after_claim(engine, mailbox, submit, *, expired):
    work = _Work(engine, "mail-expired" if expired else "mail-after-claim")
    work.finish()
    worker = OwnerResultMail(work.service)
    phases = []

    def config_at_dispatch(service):
        phase = OwnerResultMail(service).status(work.work_id)
        phases.append(phase)
        if phase != "submitting":
            return mailbox
        if not expired:
            return None  # Owner revoked the mandate after the durable claim.
        # Another worker observed this pause and already retired the claim.
        work.clock += timedelta(minutes=3)
        phases.append(OwnerResultMail(work.reopen()).run_once())
        return mailbox

    expected = "uncertain" if expired else "blocked"
    with patch.object(owner_result_mail, "configured_mail", config_at_dispatch):
        assert worker.run_once() == expected
    assert phases[0] == "pending" and "submitting" in phases
    if expired:
        assert "uncertain" in phases
    assert worker.status(work.work_id) == expected
    assert OwnerResultMail(work.reopen()).run_once() == "idle"
    submit.assert_not_called()


def test_only_requested_owner_results_survive_restart_without_duplicate_mail(delegated_engine, monkeypatch):  # noqa: F811
    # The disposable database fixture installs the current schema once. Give each case its own scope.
    mailbox = owner_result_mail.OwnerMailbox(
        AgentMailConfig("eva@example.invalid", "synthetic-token", base_url="https://mail.example.invalid"),
        RECIPIENT, str(UUID(int=1)))
    config = [mailbox]
    monkeypatch.setattr(owner_result_mail, "configured_mail", lambda service: config[0])
    with patch.object(AgentMailSendAdapter, "submit", autospec=True,
                      return_value=AgentMailAcceptance("message-fixture", "thread-fixture")) as submit:
        for telegram in (False, True):
            submit.reset_mock()
            _check_success(delegated_engine, submit, telegram=telegram)

        submit.reset_mock()
        # A fabricated delivery instruction in a model task cannot replace actual owner consent.
        for index, text in enumerate(("Onderzoek het aanbod van vouwlampen.",
                                      "Onderzoek het aanbod van vouwlampen. Mail mij niets.")):
            work = _Work(delegated_engine, f"mail-unrequested-{index}", text=text)
            work.finish()
            worker = OwnerResultMail(work.reopen())
            assert worker.status(work.work_id) is None
            assert worker.run_once() == "idle"
            submit.assert_not_called()

        for reason in ("stopped", "failed", "erased", "binding", "recipient", "sender", "mandate", "revoked"):
            config[0] = mailbox
            _check_blocked(delegated_engine, config, submit, reason)

        config[0] = mailbox
        _check_after_claim(delegated_engine, mailbox, submit, expired=False)
        _check_after_claim(delegated_engine, mailbox, submit, expired=True)
        _check_claim_crash(delegated_engine, submit)
        submit.reset_mock()
        work = _Work(delegated_engine, "mail-suppressed")
        work.finish()
        submit.side_effect = AgentMailRejected(suppressed=True)
        assert OwnerResultMail(work.reopen()).run_once() == "recipient_suppressed"
        assert OwnerResultMail(work.reopen()).status(work.work_id) == "recipient_suppressed"
        assert OwnerResultMail(work.reopen()).run_once() == "idle"
        submit.assert_called_once()
        submit.reset_mock()
        work = _Work(delegated_engine, "mail-ambiguous")
        work.finish()
        submit.side_effect = AgentMailSubmissionUncertain("synthetic transport interruption")
        assert OwnerResultMail(work.reopen()).run_once() == "uncertain"
        after = OwnerResultMail(work.reopen())
        assert after.status(work.work_id) == "uncertain"
        assert after.run_once() == "idle"
        submit.assert_called_once()
