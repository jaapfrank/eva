"""One private job may have several attempts. Use disposable, synthetic data only."""
import hashlib
from datetime import timedelta
from dataclasses import replace

from eva.application.conversation import ConversationTurn
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
from tests.postgres.test_budget_failure_report import setup
from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_delegated_work_store import _usage
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_work_outcome_audit import audit


def _save(store, call, finished):
    text = "Result of synthetic task"
    result = DelegatedDigitalWorkResult.model_validate(dict(contract="DelegatedDigitalWorkResult/v4",
        schema_version=4, work_id=call.work_id, call_id=call.call_id, output=text,
        output_sha256=hashlib.sha256(text.encode()).hexdigest(), spec_sha256=call.spec.sha256,
        usage=_usage().to_payload(), completed_at=finished.strftime("%Y-%m-%dT%H:%M:%SZ")))
    store.record_success(call, result, now=finished)


def test_goal_keeps_original_denominator_and_binds_receipt_to_final_attempt(database):
    label = "goal-resume"
    store, profile, service, work_id, clock = setup(database, label)
    owner = service._owner
    turn = ConversationTurn.private("tenant:"+label, "installation:"+label, str(service.owner_principal_id),
        "dashboard:"+str(service.principal_binding_id), "message", "Prepare report",
        clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert service.private_return(turn, "poll")["result"] is None

    def begin(second):
        claim = store.claim_next(worker_id="worker:goal", release=profile.release, now=NOW+timedelta(seconds=second))
        assert claim is not None
        call = store.start_call(claim, now=NOW+timedelta(seconds=second+1))
        assert call is not None
        return call

    store.record_failure(begin(1), usage=_usage(), error_code="incomplete_work",
        error_fingerprint="e"*64, failure_report="Missing check.", ambiguous=False, now=NOW+timedelta(seconds=3))
    clock[0] = NOW+timedelta(seconds=40)
    first = service.private_return(turn, "poll")["result"]
    assert first["work_id"] == work_id
    service.private_return(turn, "ack", work_id=work_id, operation_id=first["operation_id"])
    clock[0] += timedelta(seconds=1)
    continuing = replace(turn, message_id="resume", text="Continue this work",
        occurred_at=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
    resumed = service.execute("resume", continuing, work_id=work_id, request_key="resume:one")
    assert resumed["created"]
    call = begin(42)
    assert call.work_id == resumed["work"]["work_id"]
    finished = NOW + timedelta(seconds=44)
    _save(store, call, finished)
    assert store.load(call.work_id, **owner).state == "succeeded"
    rows = audit(database)
    goal = rows["digital", "incomplete_work"]
    retry = rows["digital", "result"]
    assert goal.goals == goal.first_failed == goal.goals_saved == goal.saved_after_resume == 1
    assert goal.goals_ack == 1 and goal.goals_saved_ack == 0
    assert goal.saved_dashboard == goal.saved_dashboard_unclaimed == 1
    assert goal.saved_unclaimed == 1 and goal.saved_unconfirmed == 0
    assert goal.saved_offered == goal.saved_receipted == 0
    assert goal.goals_offered == 1 and goal.goals_receipted == 0
    assert retry.attempts == retry.resumed == 1 and retry.goals == retry.unlinked_attempts == 0
    clock[0] = finished + timedelta(seconds=40)
    second = service.private_return(turn, "poll")["result"]
    assert second["work_id"] == call.work_id
    pending = audit(database)["digital", "incomplete_work"]
    assert pending.saved_dashboard == 1 and pending.saved_dashboard_unclaimed == 0
    assert pending.saved_unclaimed == 0 and pending.saved_unconfirmed == 1
    assert pending.saved_offered == pending.saved_receipted == 0
    service.private_return(turn, "ack", work_id=call.work_id, operation_id=second["operation_id"])
    final = audit(database)["digital", "incomplete_work"]
    assert final.goals_ack == final.goals_saved_ack == 1
    assert final.saved_offered == 1 and final.saved_receipted == 0
    assert final.saved_dashboard == 1 and final.saved_dashboard_unclaimed == 0
    assert final.saved_unclaimed == final.saved_unconfirmed == 0
    assert final.goals_offered == 1 and final.goals_receipted == 0
    cutoff = audit(database, finished - timedelta(hours=168))
    assert cutoff["digital", "incomplete_work"].goals_saved == 0
    assert cutoff["digital", "not_final_in_window"].goals == 0
    outside = audit(database, NOW + timedelta(seconds=1))["digital", "result"]
    assert outside.unlinked_attempts == 1 and outside.goals == 0

    other, _, authority, stop_id, _ = setup(database, "goal-stop")
    other.request_stop(stop_id, **authority._owner, now=NOW+timedelta(seconds=1))
    stopped = audit(database)["digital", "stop"]
    assert stopped.goals == stopped.goals_with_stop == 1
    assert stopped.saved_unclaimed == stopped.saved_unconfirmed == 0
    assert stopped.goals_offered == stopped.goals_receipted == 0
    assert stopped.first_failed == stopped.goals_saved == stopped.goals_ack == 0


def test_private_alias_and_stops_before_completion_or_after_uncertain_call(database):
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService

    label = "goal-stop-timing"
    store, profile, service, work_id, clock = setup(database, label)
    clock[0] += timedelta(seconds=1)
    claim = store.claim_next(worker_id="worker:goal", release=profile.release, now=clock[0])
    assert claim is not None
    clock[0] += timedelta(seconds=1)
    call = store.start_call(claim, now=clock[0])
    assert call is not None
    clock[0] += timedelta(seconds=1)
    store.record_failure(call, usage=_usage(), error_code="provider_unavailable",
        error_fingerprint="e"*64, ambiguous=True, now=clock[0])
    clock[0] += timedelta(seconds=1)
    store.request_stop(work_id, **service._owner, now=clock[0])
    before = audit(database, clock[0]-timedelta(days=7))["digital", "provider_unavailable"]
    assert before.first_unresolved == 1 and before.goals_with_stop == 0
    after = audit(database)["digital", "provider_unavailable"]
    assert after.first_unresolved == 0 and after.goals_with_stop == 1

    alias = "telegram:42"
    bridge = DelegatedWorkOwnerService(store, **service._owner, digital_profile=profile,
        clock=lambda: clock[0], private_bridge_principal_loader=lambda: alias)
    clock[0] += timedelta(seconds=1)
    turn = ConversationTurn.private("tenant:"+label, "installation:"+label, alias, alias,
        "telegram:42:1", "Prepare report", clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
    PostgresConversationJournal(database, bridge.conversation_scope).admit(turn)
    second = bridge.execute("digital", turn, task=turn.text, request_key="telegram")["work"]["work_id"]
    clock[0] += timedelta(seconds=1)
    claimed = store.claim_next(worker_id="worker:alias", release=profile.release, now=clock[0])
    assert claimed is not None and claimed.work_id == second
    clock[0] += timedelta(seconds=1)
    assert store.start_call(claimed, now=clock[0]) is not None
    clock[0] += timedelta(seconds=1)
    store.request_stop(second, **bridge._owner, now=clock[0])
    pending = audit(database)["digital", "not_final_in_window"]
    assert pending.goals == pending.goals_with_stop == 1 and pending.unlinked_attempts == 0


def test_private_alias_with_dashboard_name_is_not_the_owner_chat(database):
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService

    label = "goal-alias-dashboard"
    store, profile, service, work_id, clock = setup(database, label)
    clock[0] += timedelta(seconds=1)
    store.request_stop(work_id, **service._owner, now=clock[0])
    alias = "telegram:42"
    bridge = DelegatedWorkOwnerService(store, **service._owner, digital_profile=profile,
        clock=lambda: clock[0], private_bridge_principal_loader=lambda: alias)
    clock[0] += timedelta(seconds=1)
    turn = ConversationTurn.private("tenant:"+label, "installation:"+label, alias,
        "dashboard:"+str(service.principal_binding_id), "alias-message", "Prepare report",
        clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
    PostgresConversationJournal(database, bridge.conversation_scope).admit(turn)
    second = bridge.execute("digital", turn, task=turn.text, request_key="alias")["work"]["work_id"]
    clock[0] += timedelta(seconds=1)
    claimed = store.claim_next(worker_id="worker:alias", release=profile.release, now=clock[0])
    assert claimed is not None and claimed.work_id == second
    clock[0] += timedelta(seconds=1)
    call = store.start_call(claimed, now=clock[0])
    assert call is not None
    _save(store, call, clock[0] + timedelta(seconds=1))
    row = audit(database)["digital", "result"]
    assert row.goals_saved == row.saved_unclaimed == 1
    assert row.saved_dashboard == row.saved_dashboard_unclaimed == 0
