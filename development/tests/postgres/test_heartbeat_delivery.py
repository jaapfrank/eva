"""Timer recovery across independent workers on the disposable RLS database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest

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


@pytest.mark.parametrize("requested", [False, True])
def test_telegram_postponement_reuses_one_timer_and_fences_old_clicks(postgres_engine, monkeypatch, requested):
    from types import SimpleNamespace
    from eva.adapters.postgres.proactive_feedback import FeedbackScope, PostgresProactiveFeedbackStore
    from eva.bootstrap import calm_escalation_runtime, personal_day, telegram_ingress
    from eva.application.calm_escalation import format_callback_data

    now = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)
    pid = str(uuid4())
    scope = TriggerScope(str(uuid4()), str(uuid4()))
    feedback_scope = FeedbackScope(tenant_id=scope.tenant_id, installation_id=scope.installation_id)
    store = PostgresHouseholdTriggerStore(postgres_engine, scope)
    feedback = PostgresProactiveFeedbackStore(postgres_engine, scope=feedback_scope)
    initial = store.add_trigger(principal_id=pid, name="Toets", trigger_kind="one_shot",
        action_payload={"message": "Frans"}, fire_at=now, now=now)
    sent = []
    def send(row, text, ctx):
        note = personal_day.delivery_key(row.match_config["_fires"][-1]["token"], "12345", timer=True, requested=requested)
        sent.append(note)
        feedback.record_delivery(principal_id=pid, notification_id=note, topic_key="trigger:one_shot:toets",
            channel="telegram", tier=2, title=row.name, body=text, now=row.last_fired_at,
            expires_at=row.last_fired_at + timedelta(hours=1))
        return True
    assert EvaHeartbeatEngine(store, deliver_fn=send).tick(now).fired[0].delivered
    assert feedback.count_delivered_today(principal_id=pid, since_utc=now) == int(not requested)
    old_button = SimpleNamespace(sender_id=12345, chat_id="12345",
        callback_data=format_callback_data("snooze", sent[0]))
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(minutes=1)
    monkeypatch.setattr(personal_day, "datetime", Clock)
    monkeypatch.setattr(calm_escalation_runtime, "resolve_active_member_telegram_chat_id",
                        lambda whom, **kw: (True, "12345"))
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    handle = telegram_ingress._proactive_callback_handler(engine=postgres_engine,
        tenant_id=scope.tenant_id, installation_id=scope.installation_id)
    assert "niet gevonden" in handle(str(uuid4()), old_button)
    assert "Niet toegestaan" in handle(pid, SimpleNamespace(sender_id=8, chat_id="8",
        callback_data=old_button.callback_data))
    barrier = Barrier(2)
    def tap(_):
        barrier.wait(timeout=5)
        return handle(pid, old_button)
    with ThreadPoolExecutor(max_workers=2) as pool:
        acks = list(pool.map(tap, range(2)))
    assert sum("15.16" in ack for ack in acks) == 1
    restarted = PostgresHouseholdTriggerStore(postgres_engine, scope)
    timer, = restarted.list_triggers()
    assert timer.trigger_id == initial.trigger_id and timer.status == "active"
    assert timer.fire_at is not None and timer.fire_at == now + timedelta(minutes=16)
    assert feedback.evaluate_bandit(principal_id=pid, topic_key="trigger:one_shot:toets",
        now=timer.fire_at).backoff_until is None
    engine = EvaHeartbeatEngine(restarted, deliver_fn=send)
    assert not engine.tick(now + timedelta(minutes=15)).fired
    assert engine.tick(timer.fire_at).fired[0].delivered
    assert "niet gevonden" in handle(pid, old_button)
    assert not engine.tick(now + timedelta(hours=1)).fired
    assert len(set(sent)) == 2 and len(sent) == 2


def test_timer_update_survives_restart_and_rejects_stale_snapshot(postgres_engine):
    scope = TriggerScope(str(uuid4()), str(uuid4()))
    first = PostgresHouseholdTriggerStore(postgres_engine, scope)
    now = datetime(2026, 8, 24, 11, 0, tzinfo=timezone.utc)
    original = first.add_trigger(principal_id=str(uuid4()), name="Timer", trigger_kind="one_shot",
                                 fire_at=now + timedelta(hours=1), now=now)
    changed = first.reschedule(original, fire_at=now + timedelta(hours=2), cron_expr=None,
                               timezone_name="Europe/Amsterdam", now=now)
    second = PostgresHouseholdTriggerStore(postgres_engine, scope)
    assert changed and second.get_trigger(original.trigger_id) == changed
    assert second.reschedule(original, fire_at=now, cron_expr=None, timezone_name="UTC", now=now) is None
    assert second.set_status(original.trigger_id, "active", expected=original, fire_at=original.fire_at,
                             update_fire_at=True, now=now) is None
    assert not first.claim_due_time_triggers(now + timedelta(hours=1), lambda *_: None)
    claims = second.claim_due_time_triggers(now + timedelta(hours=2), lambda *_: None)
    assert [c.trigger_id for c in claims] == [original.trigger_id]
    assert first.reschedule(changed, fire_at=now, cron_expr=None, timezone_name="UTC", now=now) is None


def test_personal_day_bounds_future_and_allows_late_feedback(postgres_engine, monkeypatch):
    from types import SimpleNamespace
    from eva.adapters.postgres.proactive_feedback import FeedbackScope, PostgresProactiveFeedbackStore
    from eva.bootstrap.personal_day import add_personal_day, delivery_key

    now = datetime(2026, 8, 24, 11, 0, tzinfo=timezone.utc)
    old = now - timedelta(hours=5)
    pid = str(uuid4())
    scope = TriggerScope(str(uuid4()), str(uuid4()))
    store = PostgresHouseholdTriggerStore(postgres_engine, scope)
    feedback = PostgresProactiveFeedbackStore(postgres_engine, scope=FeedbackScope(scope.tenant_id, scope.installation_id))
    original = store.add_trigger(principal_id=pid, name="Old", trigger_kind="one_shot", fire_at=old, now=old,
                                 action_payload={"message": "Onthoud dit."})
    assert EvaHeartbeatEngine(store, deliver_fn=lambda *_: True).tick(old).fired[0].delivered
    original_row = store.get_trigger(original.trigger_id)
    assert original_row is not None
    token = original_row.match_config["_fires"][-1]["token"]
    unrelated = store.add_trigger(principal_id=pid, name="Other", trigger_kind="one_shot", fire_at=old, now=old,
                                  action_payload={"message": "Ander bericht."})
    assert EvaHeartbeatEngine(store, deliver_fn=lambda *_: True).tick(old).fired[0].delivered
    unrelated_row = store.get_trigger(unrelated.trigger_id)
    assert unrelated_row is not None
    other_token = unrelated_row.match_config["_fires"][-1]["token"]
    for i in range(7, 0, -1):
        store.add_trigger(principal_id=pid, name=f"Future {i}", trigger_kind="one_shot", now=old,
                          fire_at=now + timedelta(hours=i))
    for other, mode, created in ((str(uuid4()), "deterministic", old), (pid, "agent", old),
                                  (pid, "deterministic", now + timedelta(seconds=1))):
        store.add_trigger(principal_id=other, name="Excluded", trigger_kind="one_shot", execution_mode=mode,
                          now=created, fire_at=now + timedelta(minutes=5))

    def candidates(chat_id="12345"):
        return store.personal_day_triggers(principal_id=pid, now=now, before=now, through=now + timedelta(days=2),
                                           since=now - timedelta(hours=4), feedback=feedback, chat_id=chat_id)

    assert sorted(row.name for row in candidates()) == [f"Future {i}" for i in range(1, 5)]
    feedback.record_delivery(principal_id=pid, notification_id=delivery_key(token, "12345"),
                             topic_key="trigger:one_shot", channel="telegram", tier=2,
                             title="Old", body="Onthoud dit.", now=now)
    assert len(candidates()) == 5
    assert len(candidates("77777")) == 4
    feedback.record_delivery(principal_id=pid, notification_id=delivery_key(other_token, "77777", timer=True, requested=True),
                             topic_key="trigger:one_shot", channel="telegram", tier=2,
                             title="Other", body="Ander bericht.", now=now)
    assert {r.name for r in candidates() if r.last_fired_at} == {"Old"}
    assert {r.name for r in candidates("77777") if r.last_fired_at} == {"Other"}
    monkeypatch.setattr(store, "list_triggers", lambda **kw: pytest.fail("unbounded read"))
    runtime = SimpleNamespace(heartbeat=SimpleNamespace(store=store, private_feedback=feedback))
    turn = SimpleNamespace(occurred_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    facts = {}
    note, = add_personal_day(runtime, (None, pid, None, "telegram:12345"), turn, (), facts, now)
    assert note.text == "Old\nOnthoud dit."
    assert [row["text"] for row in facts["planned_reminders"]] == [f"Future {i}" for i in range(1, 5)]
    assert not add_personal_day(runtime, (None, pid, None, "telegram:67890"), turn, (), {}, now)
