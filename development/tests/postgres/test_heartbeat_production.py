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


def timer_case(postgres_engine, tmp_path, monkeypatch, response, now, tenant, installation, condition_source=None):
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
            condition_source=condition_source,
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


@pytest.mark.parametrize("event,status", [
    ("opposite", "not_met"), ("changed", "interrupted"), ("stale", "uncertain"),
    ("timeout", "uncertain"), ("unknown", "uncertain"), ("wrong_entity", "uncertain"),
    ("rotated", "missed"), ("denied", "missed"), ("paused", "cancelled"),
    ("revoked", "confirmed"), ("muted", "confirmed"), ("race", "confirmed"),
])
def test_recheck_original_condition_after_stream_loss(
    postgres_engine, tmp_path, monkeypatch, event, status,
):
    from email.message import Message
    from urllib.error import HTTPError

    from eva.adapters.connectors.home_assistant_events import HomeAssistantEventStream
    from eva.providers.cronjob_manage import _serialize_trigger

    entity = "binary_sensor.test"
    source = HomeAssistantEventStream(base_url="https://controller.example", token="fixture",
                                      admitted_domains=("binary_sensor",))
    now = datetime(2026, 8, 24, 11, tzinfo=timezone.utc)
    due = now + timedelta(minutes=2)
    initial, _, boot, family, pid, sent = timer_case(
        postgres_engine, tmp_path, monkeypatch, "telegram:55003:12", now, str(uuid4()), str(uuid4()), source)
    item = initial.store.add_trigger(principal_id=pid, name="Test", trigger_kind="ha_state",
        match_config={"entity_id": entity, "from_state": "on", "to_state": "off",
                      "for_seconds": 120, "one_shot_on_fire": True},
        action_payload={"message": "Test", "requested_tier": 2}, now=now)
    barrier = Barrier(2)
    queries, cards = [], []
    monkeypatch.setattr(calm_escalation_runtime.CalmEscalationDispatcher, "_send_wall_card",
                        lambda *args: cards.append(True))

    def observe(method, path, body):
        assert (method, path, body) == ("GET", "/api/states/" + entity, None)
        queries.append(path)
        row = {"entity_id": entity, "state": "off", "last_changed": now.isoformat()}
        if event == "race":
            barrier.wait(timeout=10)
        elif len(queries) == 1:
            if event == "opposite":
                row["state"] = "on"
            if event == "changed":
                row["last_changed"] = (now + timedelta(seconds=50)).isoformat()
            if event == "timeout":
                raise TimeoutError
            if event == "unknown":
                row["state"] = "unknown"
            if event == "wrong_entity":
                row["entity_id"] = "binary_sensor.other"
            if event == "stale":
                del row["last_changed"]
            if event == "denied":
                raise HTTPError(path, 403, "denied", Message(), None)
            if event == "paused":
                initial.store.set_status(item.trigger_id, "paused", now=due)
            if event == "revoked":
                family.update_member_or_invite(action="pause_member", target=pid)
        return row

    monkeypatch.setattr(source._conditions, "_request_json_sync", observe)
    assert not initial.engine.ingest_event("ha_state",
        {"entity_id": entity, "old_state": "on", "new_state": "off"}, now=now,
        binding=source.condition_binding(entity), changed=now)
    assert not initial.engine.tick(due - timedelta(seconds=1)).fired and not queries
    if event == "muted":
        assert initial.escalation_dispatcher is not None
        feedback = initial.escalation_dispatcher.router.store
        feedback.record_delivery(principal_id=pid, notification_id="test", topic_key="trigger:ha_state:Test",
            channel="telegram", tier=2, title="Test", body="Test", now=now)
        assert feedback.record_action("test", principal_id=pid, action="mute", now=now)
    if event == "rotated":
        source._token = "different"
    if event == "race":
        with ThreadPoolExecutor(max_workers=2) as pool:
            reports = list(pool.map(lambda b: b.engine.tick(due), [boot(due), boot(due)]))
    else:
        reports = [boot(due).engine.tick(due)]
    assert len(queries) == (0 if event == "rotated" else 2 if event == "race" else 1)
    saved = initial.store.get_trigger(item.trigger_id)
    assert saved is not None
    assert _serialize_trigger(saved, due)["last_condition"] == {"status": status, "checked_at": due.isoformat()}
    assert [f.outcome for r in reports for f in r.fired] == (
        ["delivered"] if event == "race" else ["suppressed"] if event in ("revoked", "muted") else [])
    assert not cards and len(sent) == (1 if event == "race" else 0)
    if status == "uncertain":
        assert not boot(due + timedelta(seconds=30)).engine.tick().fired and len(queries) == 1
        recovered = boot(due + timedelta(minutes=1)).engine.tick()
        assert [f.outcome for f in recovered.fired] == ["delivered"]
        assert len(queries) == 2
    assert not boot(due + timedelta(hours=1)).engine.tick().fired
    assert not cards and sent == ([("55003", "Test")] if status == "uncertain" or event == "race" else [])
