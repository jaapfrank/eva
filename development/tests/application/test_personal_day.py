"""Private member reminders from real calendar adapter through a synthetic Telegram receipt."""
from datetime import datetime, UTC, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo
import json

import pytest
from sqlalchemy import create_engine

from eva.adapters.postgres.household_triggers import InMemoryHouseholdTriggerStore
from eva.adapters.postgres.proactive_feedback import InMemoryProactiveFeedbackStore
from eva.adapters.model.private_contact import response_cue
from eva.application.calm_escalation import CalmEscalationRouter
from eva.application.conversation import ConversationActionCall, ConversationTurn
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.bootstrap import eva_heartbeat_runtime as bootstrap
from eva.bootstrap.calm_escalation_runtime import CalmEscalationDispatcher, resolve_active_member_telegram_chat_id
from eva.bootstrap.personal_day import event_start, local_plans
from eva.bootstrap import family_life
from eva.operations.personal_briefing_daemon import PersonalBriefingService

NOW = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
ZONE = ZoneInfo("Europe/Amsterdam")


def test_local_event_clocks_and_no_guessing():
    assert event_start({"start_iso": "2026-12-14T15:00:00"}, ZONE) == NOW
    assert event_start({"start": NOW.isoformat()}, ZONE) == NOW
    assert event_start({"start_utc": "2026-12-14T14:00"}, ZONE) == NOW
    assert event_start({"start_iso": "2026-07-14T16:00"}, ZONE) == NOW.replace(month=7)
    for raw in ("2026-12-14", "2026-10-25T02:20", "2026-03-29T02:20", "unknown", None):
        assert event_start({"start_iso": raw}, ZONE) is None
    assert event_start({"start_iso": NOW.isoformat(), "all_day": True}, ZONE) is None


def test_local_board_excludes_unassigned_unrelated_and_ambiguous_entries(tmp_path):
    day = {"date": "2026-12-14", "title": "Frans", "member_id": "student"}
    path = tmp_path / "wall-dashboard-config.json"
    cfg = {"members": [{"id": "student", "name": "A"}], "custom_events": [
        day, dict(day, member_id="gezin", title="Samen eten"), dict(day, member_id="b", title="Ander"),
        dict(day, date="2026-12-24"), dict(day, member_id=None)]}
    path.write_text(json.dumps(cfg))
    assert len(local_plans(tmp_path, "A", NOW)) == 2
    assert [p["title"] for p in local_plans(tmp_path, "B", NOW)] == ["Samen eten"]
    cfg["members"].append({"id": "student", "name": "B"})
    path.write_text(json.dumps(cfg))
    assert [p["title"] for p in local_plans(tmp_path, "A", NOW)] == ["Samen eten"]


@pytest.mark.parametrize("kind", ["calendar", "one_shot"])
@pytest.mark.parametrize("outcome", ["delivered", "wrong_chat", "removed", "binding_gone"])
def test_member_can_continue_the_reminder_privately(tmp_path, monkeypatch, kind, outcome):
    directory = HouseholdHeadSettings(tmp_path)
    directory.update_member_or_invite(action="upsert_member", target="study", role="gezin",
                                      display_name="Study", telegram_user_id=55003)
    member = next(m for m in directory.status()["members"] if m.get("telegram_user_id") == 55003)
    pid = member["principal_id"]
    store = InMemoryHouseholdTriggerStore()
    feedback = InMemoryProactiveFeedbackStore(tenant_id=store.scope.tenant_id, installation_id=store.scope.installation_id)
    sent, wall, reads, buttons = [], [], [], []

    def send(chat_id, text, **kwargs):
        sent.append((chat_id, text))
        buttons.extend(kwargs["buttons"][0])
        return "telegram:55004:8" if outcome == "wrong_chat" else "telegram:55003:8"

    delivery = SimpleNamespace(_api=SimpleNamespace(send_inline_message=send))
    bindings = str(tmp_path / "missing") if outcome == "binding_gone" else None
    dispatcher = CalmEscalationDispatcher(
        CalmEscalationRouter(feedback, clock=lambda: NOW),
        settings_dir=tmp_path, runtime_root=tmp_path, proactive_delivery=delivery,
        telegram_bindings_file=bindings, clock=lambda: NOW)
    monkeypatch.setattr(dispatcher, "_send_wall_card", lambda *a, **k: wall.append(1) or True)
    monkeypatch.setattr(bootstrap, "PostgresHouseholdTriggerStore", lambda *args: store)
    monkeypatch.setattr(bootstrap, "build_calm_escalation_dispatcher", lambda **kw: dispatcher)
    monkeypatch.setattr(bootstrap, "_load_agentmail_reader_and_owner", lambda: (None, None))
    monkeypatch.setattr(bootstrap, "_build_house_hooks", lambda *args: None)
    monkeypatch.setattr(bootstrap, "register_active_heartbeat", lambda hb: None)
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setattr(PersonalBriefingService, "_ha_calendar_req", lambda self: None)
    def events():
        reads.append(1)
        return {"custom_events": [
            {"id": "exam", "title": "Toets Frans", "member_id": member["member_id"],
             "date": "2026-12-14", "start_time": "15:10"},
            {"id": "other", "title": "Toets Engels", "member_id": "another",
             "date": "2026-12-14", "start_time": "15:10"}]}
    hub = SimpleNamespace(wall_dashboard=SimpleNamespace(load=events))
    monkeypatch.setattr("eva.operations.appliance_mcp_gateway.UniversalIntegrationHub", lambda root: hub)
    bundle = bootstrap.build_eva_heartbeat_bundle(
        engine=create_engine("sqlite://"), tenant_id=store.scope.tenant_id, installation_id=store.scope.installation_id,
        settings_dir=tmp_path, runtime_root=tmp_path, clock=lambda: NOW)
    assert "lead_minutes" in bundle.tool_descriptor.description
    turn = ConversationTurn.private(store.scope.tenant_id, store.scope.installation_id, pid, "telegram:55003",
                                    "question", "Ja, overhoor me maar", "2026-12-14T14:01:00Z")
    args = {"action": "add", "name": "Woordenlijst", "trigger_kind": kind,
            "message": ("{summary}" if kind == "calendar" else "Toets Frans") + ". Samen oefenen?",
            "fire_at": NOW.isoformat(), "match_config": {"keyword": "Toets", "lead_minutes": 15}}
    receipt = bundle.tool_handler.execute(turn, ConversationActionCall("id", "cronjob_manage", args))
    assert receipt.output["status"] == "created"
    row, = store.list_triggers()
    report = bundle.engine.tick()
    assert len(report.fired) == 1 and not wall
    assert report.fired[0].delivered == (outcome in ("delivered", "removed"))
    assert sent == ([] if outcome == "binding_gone" else [("55003", "Woordenlijst\nToets Frans. Samen oefenen?")])
    assert not bundle.engine.tick(NOW + timedelta(seconds=1)).fired
    assert len(reads) == int(kind == "calendar")
    if sent:
        assert all(b["text"] != "Uitvoeren" for b in buttons)
        assert any(b["text"] == "Over 15 min" and b["callback_data"].startswith("pf:snooze:pft_")
                   for b in buttons) == (kind == "one_shot")
    if outcome == "removed":
        store.remove_trigger(row.trigger_id)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(minutes=1)
    monkeypatch.setattr(family_life, "datetime", Clock)
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: False)
    monkeypatch.setattr(family_life, "_member", lambda r, p, n, t: (tmp_path, p, "Study", "telegram:55003", "bound"))
    runtime = SimpleNamespace(heartbeat=bundle.engine)
    result = family_life.with_family_context(runtime, turn, ())
    assert ("Toets Frans" in repr(result)) == (outcome == "delivered")
    if outcome == "delivered":
        assert "Woordenlijst" in result[-1].text
        assert "overhoren" in response_cue("", result, social=True)
    other = ConversationTurn.private(store.scope.tenant_id, store.scope.installation_id, str(uuid4()),
                                     "telegram:8", "other", "Hallo", turn.occurred_at)
    assert "Toets Frans" not in repr(family_life.with_family_context(runtime, other, result))

def test_strict_calendar_does_not_inherit_other_members_or_dst_gap(tmp_path, monkeypatch):
    cfg = {"members": [{"id": "person-a", "name": "Student", "calendar_entity": "calendar.private"},
                       {"id": "owner-only", "name": "Owner", "calendar_entity": "calendar.own"}],
           "custom_events": [{"member_id": "owner-only", "title": "Gat", "date": "2026-03-29", "start_time": "02:30"},
                             {"member_id": "person-a", "title": "Private", "date": "2026-03-29", "start_time": "10:00"}]}
    hub = SimpleNamespace(wall_dashboard=SimpleNamespace(load=lambda: cfg))
    svc = PersonalBriefingService(tmp_path, hub=hub)
    seen = []
    monkeypatch.setattr(svc, "_ha_calendar_req", lambda: object())
    import eva.operations.personal_briefing_daemon as briefing
    monkeypatch.setattr(briefing, "configured_family_calendar_entity", lambda: "calendar.family")
    monkeypatch.setattr(briefing, "read_calendar_events_with_location",
        lambda req, **kw: seen.append(kw["entity_id"]) or {"events": []})
    owner = {"member_id": "pid-owner", "role": "gezinshoofd", "display_name": "Owner"}
    assert svc.collect_member_events(owner, now_local=datetime(2026, 3, 28, 12, tzinfo=ZONE),
                                     personal_only=True, days=2) == []
    assert seen == ["calendar.family", "calendar.own"]
    seen.clear()
    cfg["members"].append({"id": "person-b", "name": "Owner", "calendar_entity": "calendar.hidden"})
    assert svc.collect_member_events(owner, now_local=datetime(2026, 3, 28, 12, tzinfo=ZONE),
                                     personal_only=True, days=2) == []
    assert seen == ["calendar.family"]


def test_moved_private_timer_reuses_admission_only_after_quiet_hours():
    from eva.application.calm_escalation import (
        EscalationRequest, EnvironmentAttentionContext, ChannelAvailability,
    )
    from dataclasses import replace
    router = CalmEscalationRouter(InMemoryProactiveFeedbackStore())
    prompt = EscalationRequest(principal_id=str(uuid4()), topic_key="trigger:one_shot:practice",
        title="Oefenen", body="Samen leren?", action_payload={"personal_timer": True, "private_reminder": True})
    env = EnvironmentAttentionContext(now=NOW, notifications_delivered_today=100,
        channels=ChannelAvailability(has_telegram=True, has_web_dashboard=False))
    moved = replace(prompt, requested_timer_return=True)
    assert router.route(prompt, env).suppressed
    assert router.route(moved, env).channels == ("telegram",)
    assert router.route(moved, replace(env, now=NOW.replace(hour=22))).suppressed
    assert router.route(replace(moved, action_payload={}), env).suppressed


def test_postponement_at_bedtime_gives_the_exact_next_local_time(monkeypatch):
    from eva.bootstrap import personal_day, calm_escalation_runtime
    from eva.adapters.postgres import private_postponement
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(hour=21, minute=20, microsecond=827)
    monkeypatch.setattr(personal_day, "datetime", Clock)
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setattr(calm_escalation_runtime, "resolve_active_member_telegram_chat_id",
                        lambda whom, **kw: (True, "12345"))
    def move(*args, now, due):
        assert now.microsecond == 827
        assert due == NOW.replace(day=15, hour=6, minute=30)
        return due
    monkeypatch.setattr(private_postponement, "postpone_timer", move)
    ack = personal_day.postpone_telegram(None, None, "test",
        SimpleNamespace(sender_id=12345, chat_id="12345"), "pft_fixture")
    assert "morgen 07.30" in ack
