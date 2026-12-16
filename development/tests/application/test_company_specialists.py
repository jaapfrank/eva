"""Exercise the actual private owner service against an in-memory admission double."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest

from eva.adapters.postgres.delegated_work import DelegatedWorkNotFound, PostgresDelegatedWorkStore
from eva.adapters.postgres.operational_timeline import external_timeline_scope
from eva.application.cancellation import WorkInterrupted
from eva.application.company_metrics import company_metrics
from eva.application.company_review import company_review
from eva.application.conversation import ConversationTurn
from eva.bootstrap.company_specialists import specialist_refs, specialist_status, start_specialists
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.contracts.delegated_work import DelegatedWorkSpec


NOW = datetime(2026, 12, 14, 14, tzinfo=UTC)
STAMP = "2026-12-14T14:00:00Z"


class Queue:
    scope = external_timeline_scope("tenant", "installation", "private owner scope")
    fail = None

    def __init__(self):
        self.items = {}
        self.admissions = 0

    def validate_admission_authority(self, **owner):
        pass

    def load(self, work_id, **owner):
        if work_id not in self.items:
            raise DelegatedWorkNotFound("missing")
        return self.items[work_id]

    def admit(self, *, spec, title, **kwargs):
        self.admissions += 1
        assert type(spec) is DelegatedWorkSpec
        assert not spec.grant.capability_ids and not spec.grant.child_network_access
        assert not spec.grant.context_refs and not spec.grant.workspace_ref
        assert "owner_mail" not in kwargs and "delivery_destination" not in kwargs
        if spec.work_id in self.items:
            existing = self.items[spec.work_id]
            assert existing.spec == spec
            return SimpleNamespace(work=existing, disposition="existing")
        if self.admissions == 2 and self.fail == "before":
            raise TimeoutError("no response")
        row = SimpleNamespace(spec=spec, state="admitted", title=title, result=None, usage=None,
                              call_id=None, stop_requested_at=None, error_code=None, error_fingerprint=None)
        self.items[spec.work_id] = row
        if self.admissions == 2 and self.fail == "after":
            raise TimeoutError("lost admission receipt")
        return SimpleNamespace(work=row, disposition="inserted")


@pytest.fixture
def owner():
    principal, binding = uuid4(), uuid4()
    service = DelegatedWorkOwnerService(cast(PostgresDelegatedWorkStore, Queue()), owner_principal_id=principal,
                                       principal_binding_id=binding, clock=lambda: NOW)
    def turn(channel="dashboard"):
        return ConversationTurn.private("tenant", "installation", str(principal),
                                        "dashboard:" + str(binding) if channel == "dashboard" else "telegram:41",
                                        str(uuid4()), "Analyseer mijn bedrijf", STAMP)
    return service, turn


def brief(live=True, experiments=()):
    company = "fictieve-zaak"
    profile = dict(company_id=company, name="Testbedrijf", goal="Verbeter herhaalaankopen",
                   stage="live" if live else "prelaunch", experiments=list(experiments))
    snapshot = dict(company_id=company, as_of=STAMP, requests=[
        dict(id="requestSecret", channel="demo", status="open", due_at="2026-12-13T23:00:00Z", test=False)],
        orders=[dict(id="orderSecret", channel="demo", paid_cents=106, refunded_cents=0,
                     direct_cost_cents=800, test=False)],
        channel_costs={"demo": 100}) if live else None
    metrics = company_metrics(company, snapshot, NOW)
    return {**profile, "metrics": metrics, **company_review(profile, metrics, NOW)}


def test_parallel_roles_and_replay_bind_real_work_without_source_text(owner):
    service, turn = owner
    message = turn()
    rows = start_specialists(service, message, brief(), [])
    assert [r["role"] for r in rows] == ["bedrijfsvoering", "rendement"]
    assert {r["work_id"] for r in rows} == set(service.store.items)
    assert all(r["state"] == "admitted" and "advice" not in r for r in rows)
    for work in service.store.items.values():
        assert "requestSecret" not in work.spec.task and "orderSecret" not in work.spec.task
        assert message.text not in work.spec.task and "-794" in work.spec.task
    # Crash before the company file was updated. Exact admission replay creates no duplicates.
    assert start_specialists(service, message, brief(), []) == rows
    assert len(service.store.items) == 2
    count = service.store.admissions
    assert start_specialists(service, turn("telegram"), brief(), specialist_refs(rows)) == rows
    assert service.store.admissions == count


@pytest.mark.parametrize("fail", ["before", "after"])
def test_partial_admission_reconciles_missing_receipt_before_new_attempt(owner, fail):
    service, turn = owner
    service.store.fail = fail
    rows = start_specialists(service, turn(), brief(), [])
    first, second = rows
    assert first["state"] == "admitted"
    if fail == "after":
        assert second["state"] == "admitted" and second["work_id"] in service.store.items
    else:
        assert second["state"] == "unconfirmed" and second["work_id"] is None
        assert specialist_status(service, turn(), specialist_refs(rows))[1]["state"] == "not_found"
    retried = start_specialists(service, turn(), brief(), specialist_refs(rows))
    assert retried[0] == first
    assert {r["work_id"] for r in retried} == set(service.store.items)
    assert len(service.store.items) == 2 and service.store.admissions == (3 if fail == "before" else 2)


def test_missing_data_only_bounded_advice_and_no_paid_metrics(owner):
    service, turn = owner
    rows = start_specialists(service, turn(), brief(False), [])
    assert [r["role"] for r in rows] == ["bedrijfsvoering"]
    assert "revenue_cents" not in service.store.items[rows[0]["work_id"]].spec.task
    rows = start_specialists(service, turn(), brief(False, ["winkel"]), rows)
    assert {r["role"] for r in rows} == {"groei", "bedrijfsvoering"}


def test_only_bound_complete_unexpired_result_is_returned_and_never_saved(owner):
    service, turn = owner
    rows = start_specialists(service, turn(), brief(False), [])
    work = next(iter(service.store.items.values()))
    raw = '{"summary":"Geen opdracht. Vergelijk twee kanalen.","findings":[]}'
    work.result = SimpleNamespace(output=raw, output_sha256=sha256(raw.encode()).hexdigest(), completed_at=STAMP)
    assert "advice" not in specialist_status(service, turn(), rows)[0]
    work.state = "succeeded"
    result = specialist_status(service, turn("telegram"), rows)
    assert result[0]["untrusted_model_text"] and result[0]["advice"].startswith("Geen opdracht")
    assert set(specialist_refs(result)[0]) == {"company_id", "role", "work_id", "evidence_id"}
    assert "advice" not in specialist_status(service, turn(), [dict(rows[0], company_id="other")])[0]
    work.result.output_sha256 = "0" * 64
    assert "advice" not in specialist_status(service, turn(), rows)[0]
    service._clock = lambda: NOW + timedelta(days=7)
    assert specialist_status(service, turn(), rows)[0]["state"] == "expired"
    assert service.store.admissions == 1


def test_reject_cross_company_before_admission_and_respect_cancellation(owner, monkeypatch):
    service, turn = owner
    other = brief()
    other["metrics"]["company_id"] = "other"
    with pytest.raises(ValueError):
        start_specialists(service, turn(), other, [])
    assert not service.store.items
    rows = start_specialists(service, turn(), brief(False), [])
    with pytest.raises(ValueError):
        start_specialists(service, turn(), brief(), [dict(rows[0], company_id="other")])
    def cancelled(*args, **kwargs):
        raise WorkInterrupted("stopped")
    monkeypatch.setattr(service, "execute", cancelled)
    with pytest.raises(WorkInterrupted):
        start_specialists(service, turn(), brief(), [])
    assert service.store.admissions == 1


def test_stale_snapshot_does_not_send_old_claims_or_amounts(owner):
    service, turn = owner
    company = brief()
    company["strategy"] = "Een herhaalproef voor zakelijke klanten"
    company["metrics"]["as_of"] = "2026-12-10T00:00:00Z"
    start_specialists(service, turn(), company, [])
    task, = [item.spec.task for item in service.store.items.values()]
    assert "revenue_cents" not in task and "-794" not in task
    assert company["strategy"] in task and '"actueel":false' in task
