"""Timer admission, PostgreSQL recovery and a private receipt through production wiring."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from eva.adapters.postgres.heartbeat_claim import latest_outcome
from eva.application.conversation import ConversationActionCall, ConversationTurn
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.bootstrap import calm_escalation_runtime, eva_heartbeat_runtime


def timer_case(postgres_engine, tmp_path, monkeypatch, response, now, tenant, installation):
    root = tmp_path / "runtime"
    settings = root / "work" / "model-providers"
    monkeypatch.delenv("EVA_SCENE_CONFIRMATION_FILE", raising=False)
    monkeypatch.delenv("EVA_FAMILY_LIFE_FILE", raising=False)
    monkeypatch.setenv("EVA_DATA_DIR", str(root))
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(settings))
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setattr(eva_heartbeat_runtime, "_load_agentmail_reader_and_owner", lambda: (None, None))
    monkeypatch.setattr(eva_heartbeat_runtime, "_build_calendar_reader", lambda *_: None)
    monkeypatch.setattr(eva_heartbeat_runtime, "_build_house_hooks", lambda *_: None)
    monkeypatch.setattr(eva_heartbeat_runtime, "register_active_heartbeat", lambda hb: None)
    monkeypatch.setattr(calm_escalation_runtime, "register_active_escalation_dispatcher", lambda d: None)
    family = HouseholdHeadSettings(settings)
    family.update_member_or_invite(action="upsert_member", target="test-341", role="gezin",
        display_name="Test", telegram_user_id=55003)
    pid = next(m["principal_id"] for m in family.status()["members"] if m["telegram_user_id"] == 55003)
    sent = []

    def send(chat_id, text, **kwargs):
        sent.append((chat_id, text))
        if response == "timeout":
            raise TimeoutError("no receipt")
        return response

    def boot(at):
        bundle = eva_heartbeat_runtime.build_eva_heartbeat_bundle(
            engine=postgres_engine, tenant_id=tenant, installation_id=installation,
            runtime_root=root, settings_dir=settings, clock=lambda: at,
            proactive_delivery=SimpleNamespace(_api=SimpleNamespace(send_inline_message=send)),
        )
        assert bundle.escalation_dispatcher is not None
        bundle.escalation_dispatcher._clock = lambda: at
        return bundle

    initial = boot(now)
    turn = ConversationTurn.private(tenant, installation, pid, "telegram:55003",
        str(uuid4()), "Herinner mij aan de thee.", now.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def plan(**args):
        return initial.tool_handler.execute(turn, ConversationActionCall(
            str(uuid4()), "cronjob_manage", {"action": "add", "name": "Thee", **args})).output

    return initial, plan, boot, family, pid, sent


@pytest.mark.parametrize("response,expected", [
    ("telegram:55003:12", "delivered"),
    ("telegram:55004:12", "uncertain"),
    (None, "uncertain"),
    ("timeout", "uncertain"),
    ("revoked", "suppressed"),
])
def test_timer_admission_recovery_and_exact_private_receipt(
    postgres_engine, tmp_path, monkeypatch, response, expected,
):
    now = datetime(2026, 8, 24, 11, tzinfo=timezone.utc)
    initial, plan, boot, family, pid, sent = timer_case(
        postgres_engine, tmp_path, monkeypatch, response, now, str(uuid4()), str(uuid4()))
    denied = plan(execution_mode="agent", prompt="Doe werk", fire_at=now.isoformat())
    assert denied["action_admitted"] is False and "schedule_digital_work" in str(denied["instruction"])
    quiet = plan(fire_at="2026-08-24T23:15:00", timezone_name="Europe/Amsterdam")
    assert quiet["action_admitted"] is False and quiet["time_conflict"] == "quiet"
    assert not initial.store.list_triggers()
    receipt = plan(fire_at="2026-08-24T13:02:00", timezone_name="Europe/Amsterdam")
    assert receipt["status"] == "created"
    due = now + timedelta(minutes=2)
    assert not initial.engine.tick(now).fired
    scheduled, = initial.store.list_triggers()
    assert scheduled.fire_at == due
    stale, = initial.store.claim_due_time_triggers(due, lambda *_: None)
    assert stale.trigger_id == scheduled.trigger_id and latest_outcome(stale, due) == "claimed"
    later = due + timedelta(minutes=5)
    if response == "revoked":
        family.update_member_or_invite(action="pause_member", target=pid)
    expected_messages = [] if response == "revoked" else [("55003", "Thee")]
    barrier = Barrier(2)

    def recover(bundle):
        barrier.wait(timeout=10)
        return bundle.engine.tick(later)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(recover, [boot(later), boot(later)]))
    assert sum(r.llm_calls for r in reports) == 0
    assert [f.outcome for r in reports for f in r.fired] == [expected]
    assert sent == expected_messages
    assert not initial.store.advance_fire(stale, "claimed", "executing", now=later)
    restarted = boot(later + timedelta(minutes=10))
    assert not restarted.engine.tick().fired
    saved = restarted.store.get_trigger(stale.trigger_id)
    assert saved is not None and latest_outcome(saved, later) == expected
    assert saved.fire_count == 1 and sent == expected_messages
