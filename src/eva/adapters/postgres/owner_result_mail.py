"""One durable, non-replayable AgentMail submission per private owner task."""
from datetime import timedelta
import re
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa

from eva.adapters.connectors.agentmail_send import AgentMailRejected, AgentMailSendAdapter
from eva.adapters.postgres.current_catalog import delegated_work_runs as runs
from eva.adapters.postgres.operational_timeline import (
    insert_initial_timeline_thread, operational_checkpoints as checkpoints,
    operational_events as events, transition_timeline_thread,
)
from eva.adapters.postgres.work_source_retention import retained_source_guard
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
from eva.providers import owner_result_mail as provider

_PREFIX = "owner_mail_"


def mail_options(service, spec, turn) -> dict:
    if (type(spec) is not DelegatedDigitalWorkSpec or spec.audience != "private"
            or not provider.requested(turn, spec.task)):
        return {}
    mailbox = provider.configured_mail(service)
    if mailbox is None:
        return {}
    service.validate_authority(turn)
    return {"owner_mail": mailbox.fingerprint}


def _thread(spec):
    return "owner-mail:" + canonical_sha256({"execution": spec.execution_id})


def _binding(spec, fingerprint):
    return {"work_id": spec.work_id, "spec_sha256": spec.sha256,
            "source": spec.source_ingress_sha256, "binding": fingerprint}


def record_mail(conn, scope, spec, fingerprint, now):
    if type(spec) is not DelegatedDigitalWorkSpec or spec.audience != "private":
        raise ValueError("Invalid owner result mail request")
    thread = _thread(spec)
    insert_initial_timeline_thread(conn, scope, thread_id=thread, checkpoint_id="checkpoint:" + thread,
        occurred_at=now, data=_binding(spec, fingerprint), operation_id=spec.work_id,
        event_type="OWNER_MAIL_REQUESTED", phase=_PREFIX + "pending", status="active")


def _authorized(conn, scope, spec, mailbox):
    e = events.c
    event = conn.execute(sa.select(e.payload, e.payload_sha256).where(
        e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
        e.thread_id == _thread(spec), e.sequence == 1, e.event_type == "OWNER_MAIL_REQUESTED")).one_or_none()
    return (event is not None and canonical_sha256(event.payload) == bytes(event.payload_sha256).hex()
            and event.payload.get("data") == _binding(spec, mailbox.fingerprint))


class OwnerResultMail:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.scope = self.store.scope

    def _query(self):
        c = checkpoints.c
        return sa.select(checkpoints).where(
            c.tenant_id == self.scope.tenant_id, c.installation_id == self.scope.installation_id,
            c.thread_id.like("owner-mail:%"))

    def status(self, work_id):
        with self.store.delivery_transaction() as conn:
            row = conn.execute(self._query().where(checkpoints.c.operation_id == work_id)).one_or_none()
            return row.phase.removeprefix(_PREFIX) if row else None

    def _next(self, conn, now):
        c, r = checkpoints.c, runs.c
        joined = checkpoints.outerjoin(runs, sa.and_(c.tenant_id == r.tenant_id,
            c.installation_id == r.installation_id, c.operation_id == r.work_id))
        eligible = sa.or_(
            sa.and_(c.phase == _PREFIX + "submitting", c.deadline <= now),
            sa.and_(c.phase == _PREFIX + "pending", sa.or_(r.work_id.is_(None),
                r.state.in_(("succeeded", "verified", "stopped", "failed", "needs_help")),
                r.stop_requested_at.is_not(None), r.retention_until <= now)))
        return conn.execute(self._query().select_from(joined).where(eligible)
            .order_by(c.updated_at, c.thread_id).limit(1)
            .with_for_update(of=checkpoints, skip_locked=True)).one_or_none()

    def _move(self, conn, row, phase, **data):
        now = self.service.now()
        submitting = phase == "submitting"
        transition_timeline_thread(conn, self.scope, thread_id=row.thread_id, expected_revision=row.revision,
            checkpoint_id="checkpoint:" + row.thread_id + ":" + phase, phase=_PREFIX + phase,
            status="active" if submitting else "completed" if phase == "accepted" else "needs_help",
            event_type="OWNER_MAIL_" + phase.upper(), occurred_at=now, operation_id=row.operation_id,
            deadline=now + timedelta(seconds=120) if submitting else None, data=data)
        return phase

    def _ready(self, conn, row, mailbox):
        from eva.adapters.postgres.delegated_work import DelegatedWorkStoreError

        if mailbox is None:
            return None
        try:
            self.store.validate_delivery_authority(conn, **self.service._owner)
            work = self.store.load_delivery_work(conn, row.operation_id)
        except (DelegatedWorkStoreError, ValueError):
            return None
        if (type(work.spec) is not DelegatedDigitalWorkSpec or work.spec.audience != "private"
                or work.spec.owner_principal_id != str(self.service.owner_principal_id)
                or work.spec.principal_binding_id != str(self.service.principal_binding_id)
                or work.state not in ("succeeded", "verified") or work.result is None
                or work.stop_requested_at is not None or work.retention_until <= self.service.now()
                or row.thread_id != _thread(work.spec) or not _authorized(conn, self.scope, work.spec, mailbox)):
            return None
        return work

    def run_once(self):
        with self.store.delivery_transaction() as conn:
            row = self._next(conn, self.service.now())
            if row is None:
                return "idle"
            if row.phase == _PREFIX + "submitting":
                return self._move(conn, row, "uncertain")
            work = self._ready(conn, row, provider.configured_mail(self.service))
            if work is None:
                return self._move(conn, row, "blocked")
            self._move(conn, row, "submitting", output_sha256=work.result.output_sha256)

        # The claim has committed before any network call. Never reclaim it on timeout or restart.
        state, evidence = "blocked", {}
        try:
            with retained_source_guard(self.service, work.spec) as turn:
                if turn is None:
                    raise ValueError("Missing request")
                self.service.validate_authority(turn)
                mailbox = provider.configured_mail(self.service)
                with self.store.delivery_transaction() as conn:
                    claim = conn.execute(self._query().where(checkpoints.c.thread_id == row.thread_id)
                                         .with_for_update()).one()
                    if (claim.phase != _PREFIX + "submitting" or claim.operation_id != row.operation_id
                            or claim.revision != row.revision + 1
                            or claim.deadline <= self.service.now()):
                        return "uncertain" if claim.phase != _PREFIX + "submitting" else self._move(conn, claim, "uncertain")
                    fresh = self._ready(conn, row, mailbox)
                if (mailbox is not None and fresh is not None and fresh.result == work.result
                        and provider.requested(turn, work.spec.task)):
                    message = provider.compose(mailbox, fresh.result.output,
                        attachment=bool(re.search(r"\bbijlage\b", turn.text.casefold())))
                    adapter = AgentMailSendAdapter(mailbox.config)
                    state = "uncertain"
                    receipt = adapter.submit(message, uuid5(NAMESPACE_URL, row.thread_id))
                    evidence = {"receipt_sha256": canonical_sha256({"message": receipt.message_id,
                                 "thread": receipt.thread_id}), "output_sha256": fresh.result.output_sha256}
                    state = "accepted"
        except AgentMailRejected as denial:
            state = denial.reason
        except Exception:
            # No exception text or provider data in logs. The boundary above distinguishes
            # a local denial from a possible send with no reliable acknowledgement.
            pass
        with self.store.delivery_transaction() as conn:
            claim = conn.execute(self._query().where(checkpoints.c.thread_id == row.thread_id)
                                 .with_for_update()).one()
            if claim.phase != _PREFIX + "submitting":
                return "uncertain"
            return self._move(conn, claim, state, **evidence)


def mail_status(service, work):
    if (type(work.spec) is DelegatedDigitalWorkSpec and hasattr(service.store, "delivery_transaction")
            and "mail" in work.spec.task.casefold()):
        status = OwnerResultMail(service).status(work.spec.work_id)
        if status:
            notes = {
                "recipient_suppressed": "AgentMail blokkeert dit ontvangstadres. Het resultaat is hier beschikbaar. "
                                        "De eigenaar kan de blokkade door AgentMail laten beoordelen.",
                "rejected": "AgentMail heeft de verzending geweigerd. Het resultaat is hier beschikbaar.",
                "uncertain": "Geen verzendbevestiging. Controleer verzonden berichten en verstuur niet opnieuw.",
            }
            return {"owner_mail": status, **({"owner_mail_note": notes[status]} if status in notes else {})}
    return {}


def mail_tasks(service):
    import os
    if service is None or not os.environ.get(provider.SETTING):
        return ()
    return (OwnerResultMail(service).run_once,)
