"""Timer recovery across independent workers on the disposable RLS database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

from eva.adapters.postgres.heartbeat_claim import latest_outcome
from eva.adapters.postgres.household_triggers import PostgresHouseholdTriggerStore, TriggerScope
from eva.application.eva_heartbeat import EvaHeartbeatEngine


def test_postgres_reclaims_only_unstarted_work_and_fences_old_worker(postgres_engine):
    scope = TriggerScope(str(uuid4()), str(uuid4()))
    original = PostgresHouseholdTriggerStore(postgres_engine, scope)
    now = datetime(2026, 8, 24, 11, 0, tzinfo=timezone.utc)
    pid = str(uuid4())
    for name in ("Timer", "Onzeker"):
        original.add_trigger(
            principal_id=pid, name=name, trigger_kind="one_shot", fire_at=now, now=now,
        )
    claims = {r.name: r for r in original.claim_due_time_triggers(now, lambda *_: None)}
    stale = claims["Timer"]
    sending = claims["Onzeker"]
    assert stale.status == "paused"
    assert original.advance_fire(sending, "claimed", "executing", now=now)
    assert original.advance_fire(sending, "executing", "executed", now=now)
    restarted = now + timedelta(minutes=5)
    barrier = Barrier(2)
    sent = []

    def tick(_):
        store = PostgresHouseholdTriggerStore(postgres_engine, scope)
        engine = EvaHeartbeatEngine(store, deliver_fn=lambda t, text, ctx: sent.append((t.principal_id, text)) or True)
        barrier.wait(timeout=10)
        return engine.tick(restarted)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(tick, range(2)))
    assert sent == [(pid, "Timer")]
    assert [fire.outcome for report in reports for fire in report.fired] == ["delivered"]
    assert not original.advance_fire(stale, "claimed", "executing", now=restarted)
    done = original.get_trigger(stale.trigger_id)
    assert done is not None and done.status == "completed" and done.fire_count == 1
    assert latest_outcome(done, restarted) == "delivered"
    unknown = original.get_trigger(sending.trigger_id)
    assert unknown is not None and unknown.status == "paused" and latest_outcome(unknown, restarted) == "uncertain"
    foreign = PostgresHouseholdTriggerStore(postgres_engine, TriggerScope(scope.tenant_id, str(uuid4())))
    assert not foreign.list_triggers()
    assert not foreign.advance_fire(sending, "executed", "delivered", now=restarted)


def test_open_minute_cron_does_not_hide_other_due_timers(postgres_engine):
    scope = TriggerScope(str(uuid4()), str(uuid4()))
    store = PostgresHouseholdTriggerStore(postgres_engine, scope)
    now = datetime(2026, 8, 24, 11, 0, tzinfo=timezone.utc)
    pid = str(uuid4())
    store.add_trigger(
        principal_id=pid, trigger_kind="cron", cron_expr="* * * * *", name="Thee", fire_at=now, now=now,
    )
    engine = EvaHeartbeatEngine(store, deliver_fn=lambda *_: True)
    old, = store.claim_due_time_triggers(now, engine._compute_next)
    other_time = now + timedelta(seconds=75)
    store.add_trigger(
        principal_id=pid, trigger_kind="one_shot", name="Koffie", fire_at=other_time, now=now,
    )
    other, = store.claim_due_time_triggers(other_time, engine._compute_next, limit=1)
    assert other.name == "Koffie"
    assert engine._execute_trigger(other, now=other_time, event_context={}).delivered
    restarted = now + timedelta(minutes=3)
    report = engine.tick(restarted)
    assert [r.name for r in report.fired if r.delivered] == ["Thee"]
    assert not store.advance_fire(old, "claimed", "executing", now=restarted)
    assert not engine.tick(restarted).fired
    recovered = store.get_trigger(old.trigger_id)
    assert recovered is not None and recovered.fire_count == 1


def test_private_reminder_after_restart_binds_exact_delivery(postgres_engine):
    from eva.adapters.postgres.proactive_feedback import FeedbackScope, PostgresProactiveFeedbackStore
    from eva.bootstrap.personal_day import _receipt, delivery_key
    now = datetime(2026, 8, 24, 11, 0, tzinfo=timezone.utc)
    pid = str(uuid4())
    scope = TriggerScope(str(uuid4()), str(uuid4()))
    feedback_scope = FeedbackScope(tenant_id=scope.tenant_id, installation_id=scope.installation_id)
    store = PostgresHouseholdTriggerStore(postgres_engine, scope)
    feedback = PostgresProactiveFeedbackStore(postgres_engine, scope=feedback_scope)

    def send(row, text, ctx):
        feedback.record_delivery(principal_id=pid,
            notification_id=delivery_key(row.match_config["_fires"][-1]["token"], "12345"),
            topic_key="trigger:one_shot:study", channel="telegram", tier=2,
            title=row.name, body=text, now=row.last_fired_at)
        return True

    for offset, topic in enumerate(("Frans", "Engels")):
        at = now + timedelta(seconds=offset)
        scheduled = store.add_trigger(principal_id=pid, name="Study", trigger_kind="one_shot",
            fire_at=at, action_payload={"message": topic}, now=now)
        assert EvaHeartbeatEngine(store, deliver_fn=send).tick(at).fired[0].delivered

    later = now + timedelta(minutes=5)
    restarted = PostgresHouseholdTriggerStore(postgres_engine, scope)
    receipts = PostgresProactiveFeedbackStore(postgres_engine, scope=feedback_scope)
    def read(chat):
        return _receipt(receipts, restarted.list_triggers(principal_id=pid), pid, chat, later, later)
    latest = read("telegram:12345")
    assert latest is not None and latest.text == "Study\nEngels"
    assert read("telegram:54321") is None
    assert restarted.remove_trigger(scheduled.trigger_id, principal_id=pid)
    earlier = read("telegram:12345")
    assert earlier is not None and earlier.text == "Study\nFrans"
