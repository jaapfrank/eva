"""Measure execution separately from private transfer and acknowledgement (#342)."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.subagents.tool_free_child import ToolFreeChildOutcome
from eva.application.conversation import ConversationTurn
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
from eva.operations.delegated_work_worker import DelegatedWorkWorker
from tests.postgres.test_budget_failure_report import setup
from tests.postgres.test_delegated_delivery_store import NOW, _usage
from tests.postgres.test_scheduled_failure_return import database as database


@pytest.mark.parametrize("case,state,fragment", [
    ("incomplete_work", "failed", "De tweede bron ontbreekt"),
    ("budget_exceeded", "failed", "De tweede bron ontbreekt"),
    ("at_deadline", "needs_help", "niet gestart"),
    ("claim_at_deadline", "needs_help", "niet gestart"),
    ("expired", "needs_help", "niet gestart"),
    ("expired_claim", "needs_help", "niet gestart"),
    ("timed_out", "ambiguous", "eerst teruglezen"),
    ("stop", "stopped", None),
    ("success", "succeeded", "Beide bronnen gecontroleerd"),
])
def test_one_private_outcome_for_each_attempt(database, case, state, fragment):
    label = "private-outcome-" + case
    store, profile, service, identifier, clock = setup(database, label)
    turn = ConversationTurn.private("tenant:"+label, "installation:"+label, str(service.owner_principal_id),
        "dashboard:"+str(service.principal_binding_id), "message", "Prepare report",
        NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert service.private_return(turn, "poll")["result"] is None
    calls = []
    effects = []

    class Runner:
        async def run(self, spec, *, call_id, cancellation_event=None):
            calls.append(call_id)
            clock[0] += timedelta(seconds=1)
            if case == "stop":
                store.request_stop(identifier, now=clock[0], **service._owner)
            if case == "timed_out":
                # Fake service applied the change but its response was lost.
                effects.append(call_id)
                return ToolFreeChildOutcome("timed_out", None, _usage(), False, "d"*64)
            if case in ("budget_exceeded", "incomplete_work"):
                return ToolFreeChildOutcome(case, None, _usage(), False, "e"*64,
                    failure_report="Eerste bron gelezen. De tweede bron ontbreekt. work:private:internal")
            text = "Beide bronnen gecontroleerd."
            result = DelegatedDigitalWorkResult.model_validate(dict(contract="DelegatedDigitalWorkResult/v4", schema_version=4,
                work_id=identifier, call_id=call_id, spec_sha256=spec.sha256, output=text,
                output_sha256=sha256(text.encode()).hexdigest(), usage=_usage().to_payload(),
                completed_at=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ")))
            return ToolFreeChildOutcome("succeeded", result, result.usage, False, None)

    def worker():
        return DelegatedWorkWorker(PostgresDelegatedWorkStore(database, store.scope, failure_report_clock=lambda: clock[0]), Runner(),
            worker_id="worker:outcome", release=profile.release, clock=lambda: clock[0])

    deadline = NOW + timedelta(seconds=profile.timeout_seconds)
    clock[0] = deadline + timedelta(seconds=1) if case == "expired" else NOW + timedelta(seconds=1)

    if case in ("claim_at_deadline", "expired_claim"):
        clock[0] = deadline - timedelta(seconds=1)
    if case == "at_deadline":
        clock[0] = deadline

    def after_claim():
        if case == "claim_at_deadline":
            clock[0] = deadline
        if case == "expired_claim":
            clock[0] = deadline + timedelta(seconds=1)

    assert asyncio.run(worker().run_once(on_claim=after_claim)) == ("idle" if state == "needs_help" else state)
    saved = store.load(identifier, **service._owner)
    assert saved.state == state
    assert (saved.result is not None) == (state == "succeeded")
    assert calls == ([] if state == "needs_help" else [saved.call_id])
    if case in ("incomplete_work", "budget_exceeded"):
        assert saved.failure_report and "work:private:internal" in saved.failure_report
    if state == "ambiguous":
        resumed = service.execute("resume", turn, work_id=identifier, request_key="lost-reply")
        assert resumed["prior_outcome_unknown"] and not resumed["created"]
    clock[0] += timedelta(seconds=32)
    assert asyncio.run(worker().run_once()) == "idle"
    assert effects == ([saved.call_id] if state == "ambiguous" else [])

    def restarted():
        return DelegatedWorkOwnerService(PostgresDelegatedWorkStore(database, store.scope, failure_report_clock=lambda: clock[0]),
            **service._owner, digital_profile=profile, clock=lambda: clock[0])

    with pytest.raises(ValueError):
        restarted().private_return(replace(turn, conversation_id="dashboard:"+str(uuid4())), "poll")
    with ThreadPoolExecutor(max_workers=2) as pool:
        transfers = list(pool.map(lambda _: restarted().private_return(turn, "poll")["result"], range(2)))
    assert not restarted().private_return(turn, "history")["results"]
    if state == "stopped":
        assert transfers == [None, None]
        return
    receipt, = [item for item in transfers if item is not None]
    assert receipt["outcome"] == ("completed" if state == "succeeded" else state)
    assert receipt["work_id"] == identifier and "work:" not in receipt["output"]
    assert fragment in receipt["output"]
    if state == "needs_help":
        assert fragment in service._view(saved)["failure_description"]
        assert saved.call_id is None and saved.error_code == "deadline_expired"
        assert saved.claim_count == int(case in ("claim_at_deadline", "expired_claim"))
        assert fragment in store.workboard(**service._owner, now=clock[0]).cards[0].reason
        assert not calls
    identity = {key: receipt[key] for key in ("work_id", "operation_id")}
    assert restarted().private_return(turn, "authorize", **identity)["output_sha256"] == receipt["output_sha256"]
    for _ in range(2):
        assert restarted().private_return(turn, "ack", **identity)["status"] == "acknowledged"
    clock[0] += timedelta(minutes=11)
    assert restarted().private_return(turn, "poll")["result"] is None
    assert restarted().private_return(turn, "history")["results"] == [receipt]
    assert store.load(identifier, **service._owner).state == state
    assert len(store.list_owned(**service._owner)) == 1
