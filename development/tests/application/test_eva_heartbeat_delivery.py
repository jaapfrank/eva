"""Delivery evidence, restart and runtime admission for scheduled notifications."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from eva.adapters.postgres.heartbeat_claim import latest_outcome
from eva.adapters.postgres.household_triggers import InMemoryHouseholdTriggerStore
from eva.application.conversation import ConversationActionCall, ConversationTurn
from eva.application.eva_heartbeat import EvaHeartbeatEngine
from eva.application.memory_audience import MemoryAudience
from eva.bootstrap import eva_heartbeat_runtime as runtime
from eva.contracts.base import JsonValue

NOW = datetime(2026, 8, 24, 11, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=5)
PID = str(uuid4())


def timer(store, **kwargs):
    return store.add_trigger(
        principal_id=PID, trigger_kind="one_shot", name="Thee", fire_at=NOW, now=NOW, **kwargs
    )


def test_timer_reclaims_unstarted_work_once_and_fences_old_claim():
    store = InMemoryHouseholdTriggerStore()
    row = timer(store)
    claim, = store.claim_due_time_triggers(NOW, lambda *_: None)
    assert claim.status == "paused" and latest_outcome(claim, NOW) == "claimed"
    assert not store.claim_due_time_triggers(NOW, lambda *_: None)
    barrier = Barrier(4)
    received = []

    def worker(_):
        engine = EvaHeartbeatEngine(store, deliver_fn=lambda t, text, ctx: received.append(text) or True)
        barrier.wait(timeout=5)
        return engine.tick(LATER)

    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(pool.map(worker, range(4)))
    assert not store.advance_fire(claim, "claimed", "executing", now=LATER)
    assert received == ["Thee"]
    assert sum(r.llm_calls for r in reports) == 0
    assert [f.outcome for r in reports for f in r.fired] == ["delivered"]
    result = store.get_trigger(row.trigger_id)
    assert result.status == "completed" and result.fire_count == 1


@pytest.mark.parametrize("stage", ["executing", "executed"])
def test_restart_after_start_never_resends(stage):
    store = InMemoryHouseholdTriggerStore()
    timer(store)
    claim, = store.claim_due_time_triggers(NOW, lambda *_: None)
    assert store.advance_fire(claim, "claimed", "executing", now=NOW)
    if stage == "executed":
        assert store.advance_fire(claim, "executing", "executed", now=NOW)
    assert latest_outcome(store.get_trigger(claim.trigger_id), NOW) == stage
    assert not EvaHeartbeatEngine(store, deliver_fn=lambda *_: pytest.fail("duplicate")).tick(LATER).fired
    assert latest_outcome(store.get_trigger(claim.trigger_id), LATER) == "uncertain"


@pytest.mark.parametrize("response", [False, None, "ok", TimeoutError()])
def test_missing_or_ambiguous_receipt_is_not_success(response):
    store = InMemoryHouseholdTriggerStore()
    row = timer(store)
    received = []

    def deliver(t, text, ctx):
        assert latest_outcome(store.get_trigger(t.trigger_id), NOW) == "executed"
        received.append(text)
        if isinstance(response, Exception):
            raise response
        return response

    result, = EvaHeartbeatEngine(store, deliver_fn=deliver).tick(NOW).fired
    assert not result.delivered and result.outcome == "uncertain"
    assert store.get_trigger(row.trigger_id).status == "paused"
    assert not EvaHeartbeatEngine(store, deliver_fn=deliver).tick(LATER).fired
    assert received == ["Thee"]


def test_agent_failure_and_echo_do_not_block_next_timer():
    store = InMemoryHouseholdTriggerStore()
    for prompt in ("Fout", "Echo"):
        timer(store, execution_mode="agent", action_payload={"prompt": prompt})
    timer(store)
    received = []

    def agent(t, prompt, budget, ctx):
        if prompt == "Fout":
            raise RuntimeError
        return prompt

    engine = EvaHeartbeatEngine(store, agent_fn=agent, deliver_fn=lambda t, text, ctx: received.append(text) or True)
    report = engine.tick(NOW)
    assert [fire.outcome for fire in report.fired] == ["failed", "failed", "delivered"]
    assert received == ["Thee"] and report.llm_calls == 2


def test_pause_invalidates_claim_and_overlapping_events_use_distinct_tokens():
    store = InMemoryHouseholdTriggerStore()
    timer(store)
    claim, = store.claim_due_time_triggers(NOW, lambda *_: None)
    store.set_status(claim.trigger_id, "paused", now=NOW)
    assert not store.advance_fire(claim, "claimed", "executing", now=NOW)
    assert not store.claim_due_time_triggers(LATER, lambda *_: None)
    event = store.add_trigger(principal_id=PID, trigger_kind="webhook", name="Post")
    a, b = [store.record_event_fire(event.trigger_id, fingerprint=fp, now=NOW) for fp in ("a", "b")]
    for item in (b, a):
        assert store.advance_fire(item, "claimed", "executing", now=NOW)
        assert not store.advance_fire(item, "claimed", "executing", now=NOW)
        assert store.advance_fire(item, "executing", "executed", now=NOW)
        assert store.advance_fire(item, "executed", "delivered", now=NOW)


def test_production_no_agent_rejects_work_and_respects_suppression(monkeypatch, tmp_path):
    store = InMemoryHouseholdTriggerStore()
    dispatched = []

    def dispatch(req):
        dispatched.append(req.body)
        return SimpleNamespace(suppressed=True, effective_tier=0), False

    monkeypatch.setattr(runtime, "PostgresHouseholdTriggerStore", lambda *args: store)
    monkeypatch.setattr(runtime, "build_calm_escalation_dispatcher", lambda **kw: SimpleNamespace(dispatch=dispatch))
    monkeypatch.setattr(runtime, "_load_agentmail_reader_and_owner", lambda: (None, None))
    monkeypatch.setattr(runtime, "_build_house_hooks", lambda *args: None)
    monkeypatch.setattr(runtime, "register_active_heartbeat", lambda hb: None)
    bundle = runtime.build_eva_heartbeat_bundle(
        engine=create_engine("sqlite://"), tenant_id=store.scope.tenant_id, installation_id=store.scope.installation_id,
        clock=lambda: NOW, runtime_root=tmp_path, settings_dir=tmp_path,
    )
    monkeypatch.setattr(bundle.tool_handler, "_load_members", lambda: [
        {"principal_id": PID, "role": "gezinshoofd", "status": "active"},
    ])
    props = bundle.tool_descriptor.input_schema["properties"]
    assert isinstance(props, dict) and "prompt" not in props
    mode_schema = props["execution_mode"]
    assert isinstance(mode_schema, dict) and mode_schema["enum"] == ["deterministic"]
    turn = ConversationTurn(
        tenant_id=store.scope.tenant_id, installation_id=store.scope.installation_id, principal_id=PID,
        conversation_id="dashboard:test", message_id=str(uuid4()), text="Test", occurred_at="2026-08-24T11:00:00Z",
        audience=MemoryAudience.private_person(principal_id=PID),
    )

    def execute(**args):
        return bundle.tool_handler.execute(turn, ConversationActionCall("id", "cronjob_manage", args)).output

    for mode in ("agent", "deterministic"):
        args: dict[str, JsonValue] = {
            "action": "add", "name": "Werk", "execution_mode": mode, "prompt": "Doe werk", "fire_at": NOW.isoformat(),
        }
        receipt = bundle.tool_handler.execute(turn, ConversationActionCall("id", "cronjob_manage", args))
        assert receipt.output["status"] == "invalid_input"
        instruction = receipt.output["instruction"]
        assert isinstance(instruction, str) and "schedule_digital_work" in instruction
        assert bundle.tool_handler.can_continue_after(turn, receipt)
    assert not store.list_triggers()
    timer(store, execution_mode="agent", action_payload={"prompt": "Doe werk"})
    assert execute(action="add", name="Thee", fire_at=NOW.isoformat())["status"] == "created"
    report = bundle.engine.tick()
    assert report.llm_calls == 0 and dispatched == ["Thee"]
    assert [fire.outcome for fire in report.fired] == ["unavailable", "suppressed"]
    assert all(not fire.delivered for fire in report.fired)
    items = execute(action="list")["triggers"]
    assert isinstance(items, list) and len(items) == 2
    for item, expected in zip(items, ("unavailable", "suppressed"), strict=True):
        assert isinstance(item, dict) and item["last_outcome"] == expected
        assert item["status"] == "paused" and "_fires" not in item


@pytest.mark.parametrize(("route", "response", "confirmed"), [
    ("inline", {"ok": True}, False),
    ("inline", "telegram:55004:8", False),
    ("inline", "telegram:55003:0", False),
    ("inline", "telegram:55003:8", True),
    ("owner", None, False),
    ("owner", True, False),
    ("owner", "telegram:55003:8", True),
    ("member", {"chat": {"id": 55003, "type": "private"}}, False),
    ("member", {"chat": {"id": 55003, "type": "private"}, "message_id": 8, "text": "Anders"}, False),
    ("member", {"chat": {"id": 55003, "type": "private"}, "message_id": 8, "text": "Thee"}, True),
])
def test_production_dispatcher_requires_confirmed_private_telegram(
    monkeypatch, tmp_path, route, response, confirmed,
):
    from eva.adapters.postgres.proactive_feedback import InMemoryProactiveFeedbackStore
    from eva.application.calm_escalation import CalmEscalationRouter, ChannelAvailability, EnvironmentAttentionContext
    from eva.application.household_head_settings import HouseholdHeadSettings
    from eva.bootstrap.calm_escalation_runtime import CalmEscalationDispatcher

    household = HouseholdHeadSettings(tmp_path)
    household.update_member_or_invite(
        action="upsert_member", target="test-341", role="gezin", display_name="Test", telegram_user_id=55003,
    )
    pid = next(m["principal_id"] for m in household.status()["members"] if m["telegram_user_id"] == 55003)
    store = InMemoryHouseholdTriggerStore()
    row = store.add_trigger(principal_id=pid, name="Thee", trigger_kind="one_shot", fire_at=NOW, now=NOW)
    sent = []

    def deliver(text, *, expected_chat_id):
        if route == "member":
            raise RuntimeError("saved Telegram destination differs from verified owner")
        sent.append(("owner", expected_chat_id, text))
        return response

    def send_inline(chat_id, text, **kwargs):
        sent.append(("inline", chat_id, text))
        return response

    def send_message(method, payload, **kwargs):
        sent.append(("member", payload["chat_id"], payload["text"]))
        return response

    api = SimpleNamespace(_call=send_message, send_inline_message=send_inline if route == "inline" else None)
    delivery = SimpleNamespace(_api=api, deliver_text=deliver)
    dispatcher = CalmEscalationDispatcher(
        CalmEscalationRouter(InMemoryProactiveFeedbackStore(), clock=lambda: NOW),
        settings_dir=tmp_path, runtime_root=tmp_path, proactive_delivery=delivery, clock=lambda: NOW,
        environment_probe=lambda p, now: EnvironmentAttentionContext(
            now=now, channels=ChannelAvailability(has_telegram=True)
        ),
    )
    monkeypatch.setattr(runtime, "PostgresHouseholdTriggerStore", lambda *args: store)
    monkeypatch.setattr(runtime, "build_calm_escalation_dispatcher", lambda **kw: dispatcher)
    monkeypatch.setattr(runtime, "_load_agentmail_reader_and_owner", lambda: (None, None))
    monkeypatch.setattr(runtime, "_build_house_hooks", lambda *args: None)
    monkeypatch.setattr(runtime, "register_active_heartbeat", lambda hb: None)
    bundle = runtime.build_eva_heartbeat_bundle(
        engine=create_engine("sqlite://"), tenant_id=store.scope.tenant_id, installation_id=store.scope.installation_id,
        clock=lambda: NOW, runtime_root=tmp_path, settings_dir=tmp_path, proactive_delivery=delivery,
    )
    fire, = bundle.engine.tick().fired
    assert sent == [(route, "55003", "Thee")]
    assert fire.delivered is confirmed
    assert fire.outcome == ("delivered" if confirmed else "uncertain")
    assert store.get_trigger(row.trigger_id).status == ("completed" if confirmed else "paused")
    assert not bundle.engine.tick(LATER).fired


def test_one_minute_cron_never_buries_its_unstarted_claim():
    store = InMemoryHouseholdTriggerStore()
    store.add_trigger(
        principal_id=PID, trigger_kind="cron", cron_expr="* * * * *", name="Thee", fire_at=NOW, now=NOW,
    )
    received = []
    worker = EvaHeartbeatEngine(store, deliver_fn=lambda t, text, ctx: received.append(text) or True)
    claim, = store.claim_due_time_triggers(NOW, worker._compute_next)
    assert not worker.tick(NOW + timedelta(minutes=1)).fired
    assert len(worker.tick(LATER).fired) == 1
    assert not worker.tick(LATER).fired
    assert not store.advance_fire(claim, "claimed", "executing", now=LATER)
    row = store.get_trigger(claim.trigger_id)
    assert row.fire_count == 1 and row.fire_at == LATER + timedelta(minutes=1)
    assert received == ["Thee"]
