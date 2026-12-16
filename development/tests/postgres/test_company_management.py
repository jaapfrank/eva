"""Two internal specialists, actual PostgreSQL journal, no external calls or delivery."""

import hashlib
import json
from dataclasses import replace
from datetime import timedelta

from tests.application.test_company_specialists import brief
from tests.postgres.test_delegated_delivery_store import (
    DelegatedWorkResult,
    _release,
    _usage,
)
from tests.postgres.test_private_work_return import setup
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.bootstrap.company_specialists import (
    specialist_refs,
    specialist_status,
    start_specialists,
)


def test_company_admission_replay_and_output(database):
    service, old, clock = setup(database, "company-specialists", voice=False)
    turn = replace(
        old,
        message_id="dashboard:business-trial",
        text="Start de bedrijfsanalyse voor Testbedrijf",
    )
    PostgresConversationJournal(database, service.conversation_scope).admit(turn)
    # Use a snapshot from this fixture's clock.
    sample = brief(live=False, experiments=["test"])
    jobs = start_specialists(service, turn, sample, [])
    assert len(jobs) == 2 and all(r["state"] == "admitted" for r in jobs)
    assert jobs == start_specialists(service, turn, sample, [])
    refs = specialist_refs(jobs)
    assert start_specialists(service, turn, sample, refs) == jobs
    now = clock[0]
    queue = service.store
    ids = {row["work_id"] for row in jobs}
    assert len(ids) == 2
    for _ in jobs:
        profile = queue.load(jobs[0]["work_id"], **service._owner).spec
        claim = queue.claim_next(
            worker_id="worker:test",
            release=_release(profile),
            now=now + timedelta(seconds=1),
        )
        assert claim is not None
        call = queue.start_call(claim, now=now + timedelta(seconds=2))
        assert call is not None
        spec = call.spec
        assert spec.work_id in ids and not spec.grant.capability_ids
        ids.remove(spec.work_id)
        output = json.dumps(
            {"summary": "Onderzoek eerst de meetbaarheid.", "findings": []}
        )
        completed = now + timedelta(seconds=3)
        result = DelegatedWorkResult.model_validate(
            {
                "contract": "DelegatedWorkResult/v1",
                "schema_version": 1,
                "work_id": spec.work_id,
                "call_id": call.call_id,
                "output": output,
                "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
                "spec_sha256": spec.sha256,
                "usage": _usage().to_payload(),
                "completed_at": completed.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
        queue.record_success(call, result, now=completed)
    clock[0] += timedelta(seconds=5)
    results = specialist_status(service, turn, refs)
    assert all(
        r["state"] == "succeeded" and r["advice"].startswith("Onderzoek")
        for r in results
    )
    assert specialist_refs(results) == refs
