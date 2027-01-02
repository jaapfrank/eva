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
    if kind == "one_shot":
        monkeypatch.setattr(feedback, "count_delivered_today", lambda **kwargs: 99)
        assert row.match_config["_requested_by_recipient"] == pid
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

def test_only_current_bound_reminders_enter_the_personal_window():
    from eva.adapters.postgres.private_postponement import delivery_key
    from eva.bootstrap.personal_day import add_personal_day

    issued = NOW - timedelta(minutes=10)
    recipient = "B"
    base = dict(principal_id=recipient, trigger_kind="one_shot", execution_mode="deterministic",
                created_at=issued, status="active", last_fired_at=None, match_config={},
                tenant_id="tenant", installation_id="installation")
    upcoming = [SimpleNamespace(**base, fire_at=NOW + timedelta(minutes=m),
                                action_payload={"message": f"Plan {m}"}) for m in (5, 2, 4, 1, 3)]
    latest = SimpleNamespace(**{**base, "status": "completed", "last_fired_at": issued,
        "match_config": {"_fires": [{"token": "fire", "state": "delivered"}]}})
    other = SimpleNamespace(**{**vars(upcoming[0]), "principal_id": "A", "fire_at": NOW + timedelta(seconds=1)})
    note = dict(principal_id=recipient, channel="telegram", outcome="pending", created_at=issued,
                tenant_id="tenant", installation_id="installation", title="Plan", body="Samen kijken?",
                notification_id=delivery_key("fire", "1", timer=True, requested=True))
    notes = [SimpleNamespace(**{**note, "body": "Andere melding", **change}) for change in (
        {"principal_id": "A"}, {"installation_id": "elsewhere"}, {"tenant_id": "other"},
        {"notification_id": delivery_key("fire", "2")}, {"created_at": NOW - timedelta(hours=5)},
        {"created_at": NOW + timedelta(seconds=1)}, {"outcome": "dismissed"})]
    notes.append(SimpleNamespace(**note))
    runtime = SimpleNamespace(heartbeat=SimpleNamespace(
        store=SimpleNamespace(list_triggers=lambda **kw: [other, *upcoming, latest]),
        private_feedback=SimpleNamespace(list_recent=lambda **kw: notes)))
    member = (None, recipient, "Name", "telegram:1", "binding")
    turn = SimpleNamespace(occurred_at="2026-12-14T14:00:00Z")
    facts = {}
    recent = add_personal_day(runtime, member, turn, (), facts, NOW.astimezone(ZONE))
    assert [r["text"] for r in facts["planned_reminders"]] == ["Plan 1", "Plan 2", "Plan 3", "Plan 4"]
    assert len(recent) == 1 and recent[0].text == "Plan\nSamen kijken?"
    assert add_personal_day(runtime, member, turn, recent, facts, NOW.astimezone(ZONE)) == recent
    latest.principal_id = "A"
    assert add_personal_day(runtime, member, turn, (), facts, NOW.astimezone(ZONE)) == ()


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


def test_self_timer_honors_quiet_hours_and_mute_but_not_implicit_silence(monkeypatch):
    from dataclasses import replace
    from eva.application.calm_escalation import EscalationRequest, EnvironmentAttentionContext, ChannelAvailability
    feedback = InMemoryProactiveFeedbackStore()
    router = CalmEscalationRouter(feedback)
    req = EscalationRequest(principal_id=str(uuid4()), topic_key="trigger:one_shot:practice",
        title="Oefenen", body="Samen leren?", requested_by_recipient=True,
        action_payload={"personal_timer": True, "private_reminder": True})
    env = EnvironmentAttentionContext(now=NOW, notifications_delivered_today=99,
        channels=ChannelAvailability(has_telegram=True, has_web_dashboard=False))
    state = feedback.evaluate_bandit(principal_id=req.principal_id, topic_key=req.topic_key, now=NOW)
    backoff = replace(state, tier_penalty=3, backoff_until=NOW + timedelta(days=1))
    monkeypatch.setattr(feedback, "evaluate_bandit", lambda **kwargs: backoff)
    assert router.route(req, env).channels == ("telegram",)
    assert router.route(replace(req, requested_by_recipient=False), env).suppressed
    assert router.route(req, replace(env, now=NOW.replace(hour=22))).reason == "quiet_hours"
    monkeypatch.setattr(feedback, "evaluate_bandit", lambda **kwargs: replace(backoff, muted=True))
    assert router.route(req, env).reason == "topic_muted"


def test_invalid_or_quiet_time_is_not_promised_and_parent_cannot_claim_self_priority(monkeypatch):
    from eva.providers.cronjob_manage import CronjobManageConversation, _parse_iso_utc
    from eva.application.calm_escalation import default_attention_policy
    store = InMemoryHouseholdTriggerStore()
    owner, child = str(uuid4()), str(uuid4())
    tool = CronjobManageConversation(store, clock=lambda: NOW, attention_policy=default_attention_policy())
    monkeypatch.setattr(tool, "_load_members", lambda: [
        {"principal_id": owner, "display_name": "A", "role": "gezinshoofd", "status": "active"},
        {"principal_id": child, "display_name": "B", "role": "gezin", "status": "active"}])
    turn = ConversationTurn.private(store.scope.tenant_id, store.scope.installation_id,
        owner, "telegram:123", "telegram:123:4", "Oefenen", "2026-12-14T14:00:00Z")

    def plan(at):
        return tool.execute(turn, ConversationActionCall("id", "cronjob_manage", {
            "action": "add", "name": "Oefenen", "target_member": "B", "fire_at": at,
            "match_config": {"_requested_by_recipient": child}}))

    for when in ("2026-12-14T13:00:00Z", "2026-12-14T21:30:00Z", "2026-12-15T06:29:00Z"):
        receipt = plan(when)
        assert not receipt.output["action_admitted"] and tool.can_continue_after(turn, receipt)
        assert not store.list_triggers()
    from eva.application.turn_recovery import timer_question
    quiet = plan("2026-12-15T06:00:00Z")
    assert "15-12 om 07.30" in timer_question(quiet, ())
    assert plan("2026-12-15T06:30:00Z").output["status"] == "created"
    row, = store.list_triggers()
    assert row.principal_id == child and "_requested_by_recipient" not in row.match_config
    for invalid in ("2026-03-29T02:30", "2026-10-25T02:30", "2026-12-14"):
        with pytest.raises(ValueError):
            _parse_iso_utc(invalid, "Europe/Amsterdam")
    tool._clock = lambda: NOW + timedelta(days=1)
    assert tool.execute(turn, ConversationActionCall("pause", "cronjob_manage",
        {"action": "pause", "trigger_id": row.trigger_id})).output["status"] == "paused"
    resume = tool.execute(turn, ConversationActionCall("resume", "cronjob_manage",
        {"action": "resume", "trigger_id": row.trigger_id}))
    assert "voorbij" in timer_question(resume, ())
    assert store.list_triggers()[0].status == "paused"
