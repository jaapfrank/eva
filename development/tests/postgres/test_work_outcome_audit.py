"""Audit Core admission, real worker failure and private transfer in separate scopes."""
import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.projection.hindsight import HindsightMemoryEngine
from eva.application.conversation import ConversationTurn, IdentityProfile
from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner
from eva.operations.delegated_work_worker import DelegatedWorkWorker
from eva.providers.mcp_autonomy import _SourceTurnLoader
from tests.postgres.test_budget_failure_report import setup
from tests.postgres.test_delegated_delivery_store import NOW, admit, setup as telegram, succeed
from tests.postgres.test_scheduled_failure_return import database as database


def audit(database, start=NOW):
    query = (Path(__file__).resolve().parents[2] / "tools/work_outcomes.sql").read_text()
    with database.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SELECT set_config('eva.audit_start', %s, true)", (start.isoformat(),))
        return {(row.kind, row.category): row for row in conn.exec_driver_sql(query)}


def test_cross_scope_failure_then_separate_transport_receipt(database):
    label = "audit-worker"
    store, profile, service, work_id, clock = setup(database, label, separate=True)
    turn = ConversationTurn.private("tenant:"+label+"-conversation", "installation:"+label+"-conversation",
        str(service.owner_principal_id), "dashboard:"+str(service.principal_binding_id),
        "message", "Prepare report", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert service.conversation_scope != store.scope
    assert service.private_return(turn, "poll")["result"] is None
    clock[0] += timedelta(seconds=1)
    called = []

    class BrokenModel:
        def generate(self, source, *args, **kwargs):
            called.append(source == turn)
            raise RuntimeError("private fault")

    authority = SimpleNamespace(scope=service.conversation_scope, authorize_turn=service.validate_authority)
    tasks = PostgresDelegatedWorkStore(database, store.scope)
    runner = DelegatedDigitalRunner(tasks, profile,
        source_loader=_SourceTurnLoader(database, authority),
        memory=SimpleNamespace(recall_for_presence=HindsightMemoryEngine._empty_presence),
        model=BrokenModel(), identity=IdentityProfile("Eva", "Helpful", ("Be honest",)),
        connector_tools=(SimpleNamespace(action_names=profile.capability_ids,
                                         pending=lambda *a, **k: None, available_for=lambda *a, **k: True,
                                         active_context=lambda *a, **k: ()),),
        clock=lambda: clock[0])
    worker = DelegatedWorkWorker(tasks, runner, worker_id="worker:audit",
                                 release=profile.release, clock=lambda: clock[0])
    assert asyncio.run(worker.run_once()) == "ambiguous"
    assert called == [True]
    saved = store.load(work_id, **service._owner)
    assert saved.error_code == "internal_error" and saved.result is None
    assert audit(database, NOW - timedelta(days=7)) == {}
    failure = audit(database)["digital", "internal_error"]
    assert failure.started == failure.usage_records == 1
    assert failure.claims == failure.failure_reports == 0
    clock[0] += timedelta(seconds=32)
    notice = service.private_return(turn, "poll")["result"]
    assert notice["outcome"] == "ambiguous" and "private fault" not in notice["output"]
    failure = audit(database)["digital", "internal_error"]
    assert failure.claims == 1 and failure.private_offers == 0
    for _ in range(2):
        service.private_return(turn, "ack", work_id=work_id, operation_id=notice["operation_id"])
    failure = audit(database)["digital", "internal_error"]
    assert failure.private_offers == 1 and failure.transport_receipts == 0
    assert failure.multiple_transfers == 0 and asyncio.run(worker.run_once()) == "idle"

    for uncertain in ("expiry", "timeout", "ok"):
        owner, spec, dest, delivery, _, _ = telegram(database, "audit-delivery-" + str(uncertain))
        admit(owner, spec, dest)
        succeed(owner, spec)
        claim = delivery.claim_next(now=NOW+timedelta(seconds=4), lease_seconds=2)
        assert claim is not None
        if uncertain == "expiry":
            assert delivery.claim_next(now=NOW+timedelta(seconds=7)) is None
        elif uncertain == "timeout":
            delivery.mark_ambiguous(claim, "TimeoutError", now=NOW+timedelta(seconds=5))
        else:
            delivery.acknowledge(claim, "42:7", now=NOW+timedelta(seconds=5))
    result = audit(database)["other", "result"]
    assert result.attempts == result.claims == 3
    assert result.transport_receipts == 1 and result.uncertain_delivery == 2
    assert result.private_offers == result.multiple_transfers == 0
    assert audit(database, NOW+timedelta(seconds=1)) == {}
    cutoff = audit(database, NOW - timedelta(days=7) + timedelta(seconds=5))
    assert cutoff["other", "result"].claims == 3
    assert cutoff["other", "result"].transport_receipts == 0
