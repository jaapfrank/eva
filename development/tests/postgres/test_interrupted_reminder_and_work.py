"""One outage, two private routes and two leases. No household data or real sends."""
from dataclasses import replace
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa

from eva.adapters.postgres.current_catalog import delegated_work_runs
from eva.adapters.postgres.delegated_work import DelegatedWorkConflict
from eva.adapters.postgres.heartbeat_claim import latest_outcome
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.conversation import ConversationActionCall
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.contracts.timestamps import format_required_utc_timestamp as utc
from tests.application.test_contact_model import IDENTITY, Model
from tests.postgres.test_delegated_work_store import principal_bindings
from tests.postgres.test_heartbeat_production import timer_case
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_scheduled_tool_nullability import _confirm_private_return, _run_once, configured


@pytest.mark.parametrize("scenario", ["day", "quiet", "revoked", "revoked-new-first"])
def test_expired_leases_preserve_reminder_and_work_semantics(database, tmp_path, monkeypatch, scenario):
    service, turn, clock = configured(database, "shared-outage-" + scenario)
    assert isinstance(service.digital_profile, DelegatedDigitalProfile)
    service.digital_profile = replace(service.digital_profile, capability_ids=("use_connector_tool",))
    scope = service.conversation_scope
    if scenario == "quiet":
        clock[0] = clock[0].replace(hour=20, minute=27)  # 22.27 in Amsterdam, still before quiet hours.
    due = clock[0] + timedelta(minutes=2)
    timer, plan, reboot, family, recipient, sent = timer_case(
        database, tmp_path, monkeypatch, "telegram:55003:12", clock[0],
        str(scope.tenant_id), str(scope.installation_id))
    local = due.astimezone(ZoneInfo("Europe/Amsterdam")).replace(tzinfo=None)
    assert plan(fire_at=local.isoformat(), timezone_name="Europe/Amsterdam")["status"] == "created"
    scheduler = ScheduledOwnerWork(service)
    scheduler.schedule(turn, request_key="seats", request={
        "task": "Bereken stoelen voor vier tafels met zes gasten.", "run_at": utc(due)})
    assert scheduler.run_once() == "idle" and not timer.engine.tick().fired
    clock[0] = due
    reminder, = timer.store.claim_due_time_triggers(due, lambda *_: None)
    assert scheduler.run_once() == "dispatched"
    release = service.digital_profile.release
    stale = service.store.claim_next(worker_id="worker:before", release=release, now=due, lease_seconds=30)
    assert stale is not None and not sent
    assert service.store.claim_next(worker_id="worker:second", release=release, now=due) is None

    # Both processes disappear after reserving, before any side effect.
    clock[0] += timedelta(minutes=3)
    if scenario.startswith("revoked"):
        family.update_member_or_invite(action="pause_member", target=recipient)
        with database.begin() as conn:
            changed = conn.execute(sa.update(principal_bindings).where(
                principal_bindings.c.tenant_id == scope.tenant_id,
                principal_bindings.c.principal_binding_id == service.principal_binding_id).values(status="revoked"))
            assert changed.rowcount == 1

    restarted = reboot(clock[0])
    report = restarted.engine.tick()
    assert report.llm_calls == 0
    expected = "delivered" if scenario == "day" else "suppressed"
    assert [row.outcome for row in report.fired] == [expected]
    assert not timer.store.advance_fire(reminder, "claimed", "executing", now=clock[0])
    saved = restarted.store.get_trigger(reminder.trigger_id)
    assert saved is not None and latest_outcome(saved, clock[0]) == expected
    if scenario.startswith("revoked"):
        if scenario == "revoked":
            assert service.store.start_call(stale, now=clock[0]) is None
        assert service.store.claim_next(worker_id="worker:after", release=release, now=clock[0]) is None
        with database.connect() as conn:
            state = conn.execute(sa.select(delegated_work_runs.c.state, delegated_work_runs.c.error_code).where(
                delegated_work_runs.c.tenant_id == scope.tenant_id,
                delegated_work_runs.c.work_id == stale.work_id)).one()
        assert state == ("needs_help", "authority_revoked")
        assert service.store.start_call(stale, now=clock[0]) is None
    else:
        with pytest.raises(DelegatedWorkConflict, match="claim is stale"):
            service.store.start_call(stale, now=clock[0])

        def calculate(source, context):
            assert source == turn
            receipt = context["completed_action"]
            if receipt is None:
                return ConversationActionCall("count", "use_connector_tool", {"tables": 4, "guests": 6})
            assert receipt.output["status"] == "verified"
            return f'{receipt.output["calculation"]["seats"]} stoelen.'

        model = Model(calculate)
        assert ScheduledOwnerWork(service).run_once() == "idle"
        _run_once(database, service, clock, model, IDENTITY)
        assert len(model.calls) == 2
        _confirm_private_return(database, service, turn, clock, stale.work_id, "24 stoelen.")
    morning = (due + timedelta(days=1)).replace(hour=6, minute=0)
    assert not reboot(morning).engine.tick().fired
    assert sent == ([("55003", "Thee")] if scenario == "day" else [])
