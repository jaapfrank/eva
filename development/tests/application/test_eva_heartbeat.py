"""Tests for EvaHeartbeat & Prospective Memory (#101)."""

from __future__ import annotations

from datetime import UTC
from jsonschema import validate
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.providers.cronjob_manage import cronjob_descriptor

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from eva.adapters.postgres.household_triggers import (
    InMemoryHouseholdTriggerStore,
    TriggerScope,
)
from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
    ConversationTurn,
)
from eva.application.eva_heartbeat import (
    EvaHeartbeatEngine,
    MAX_AGENT_TOKENS,
    dispatch_ha_state_to_heartbeat,
    next_cron_fire_utc,
    parse_cron_expression,
    register_active_heartbeat,
)
from eva.application.memory_audience import MemoryAudience
from eva.providers.cronjob_manage import (
    CRONJOB_MANAGE_ACTION,
    CronjobManageConversation,
)


def _turn(principal_id: str) -> ConversationTurn:
    return ConversationTurn(
        tenant_id="00000000-0000-0000-0000-000000000001",
        installation_id="00000000-0000-0000-0000-000000000002",
        principal_id=principal_id,
        conversation_id="dashboard:test",
        message_id=str(uuid4()),
        text="Herinner mij morgenochtend",
        occurred_at="2026-03-28T20:00:00Z",
        audience=MemoryAudience.private_person(principal_id=principal_id),
    )


def test_cron_dst_spring_forward_and_fall_back_never_double_fires():
    # Cron step with explicit start value (5/15 -> 5, 20, 35, 50) & inverted dow range rejected
    spec = parse_cron_expression("5/15 * * * *")
    assert spec.minutes == frozenset({5, 20, 35, 50})
    with pytest.raises(ValueError):
        parse_cron_expression("0 9 * * 1,8-5")

    # Europe/Amsterdam spring-forward 2026-03-29: 02:00 jumps to 03:00 (02:30 does not exist)
    before_spring = datetime(2026, 3, 29, 0, 50, tzinfo=timezone.utc)  # 01:50 CET
    nxt_spring = next_cron_fire_utc("30 2 * * *", "Europe/Amsterdam", before_spring)
    # Snaps cleanly to post-gap 03:00 CEST = 01:00 UTC (never infinite-loops)
    assert nxt_spring == datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc)
    # Next fire after 01:00 UTC is the next day 02:30 CEST = 00:30 UTC
    after_spring = next_cron_fire_utc("30 2 * * *", "Europe/Amsterdam", nxt_spring)
    assert after_spring == datetime(2026, 3, 30, 0, 30, tzinfo=timezone.utc)

    # Europe/Amsterdam fall-back 2026-10-25: 02:30 occurs twice (00:30 UTC CEST, then 01:30 UTC CET)
    before_fall = datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc)  # 02:00 CEST
    first_fall = next_cron_fire_utc("30 2 * * *", "Europe/Amsterdam", before_fall)
    assert first_fall == datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)
    # After firing at 00:30 UTC (fold=0), it must NOT fire again at 01:30 UTC (fold=1)!
    second_fall = next_cron_fire_utc("30 2 * * *", "Europe/Amsterdam", first_fall)
    assert second_fall == datetime(2026, 10, 26, 1, 30, tzinfo=timezone.utc)


def test_quiet_hour_zero_llm_calls_and_paused_trigger_never_fires():
    store = InMemoryHouseholdTriggerStore()
    pid = str(uuid4())
    clock_now = [datetime(2026, 3, 28, 12, 0, tzinfo=timezone.utc)]
    llm_calls: list[tuple[str, int]] = []
    delivered: list[tuple[str, str]] = []

    engine = EvaHeartbeatEngine(
        store,
        clock=lambda: clock_now[0],
        deliver_fn=lambda tr, txt, ctx: delivered.append((tr.principal_id, txt)) or True,
        agent_fn=lambda tr, prompt, max_tok, ctx: llm_calls.append((prompt, max_tok)) or f"Agent: {prompt}",
    )

    # Active future one-shot + paused past one-shot
    t_future = store.add_trigger(
        principal_id=pid,
        name="Avondcheck",
        trigger_kind="one_shot",
        execution_mode="agent",
        fire_at=clock_now[0] + timedelta(hours=3),
        action_payload={"prompt": "Vat avond samen", "max_tokens": 999},
        now=clock_now[0],
    )
    t_paused = store.add_trigger(
        principal_id=pid,
        name="Gepauzeerd",
        trigger_kind="one_shot",
        execution_mode="deterministic",
        fire_at=clock_now[0] - timedelta(minutes=5),
        action_payload={"message": "Mag nooit vuren"},
        now=clock_now[0],
    )
    store.set_status(t_paused.trigger_id, "paused", now=clock_now[0])

    # Simulate a full quiet hour (60 ticks, 1 minute apart)
    for _ in range(60):
        rep = engine.tick()
        assert rep.fired == ()
        assert rep.llm_calls == 0
        clock_now[0] += timedelta(minutes=1)

    assert engine.total_llm_calls == 0
    assert delivered == []

    # Advance to fire time of agent trigger -> bounded strictly to MAX_AGENT_TOKENS (400)
    assert t_future.fire_at is not None
    clock_now[0] = t_future.fire_at + timedelta(seconds=1)
    rep = engine.tick()
    assert len(rep.fired) == 1
    assert rep.llm_calls == 1
    assert llm_calls == [("Vat avond samen", MAX_AGENT_TOKENS)]
    assert delivered == [(pid, "Agent: Vat avond samen")]
    done_future = store.get_trigger(t_future.trigger_id)
    assert done_future is not None and done_future.status == "completed"


def test_restart_idempotency_across_engine_rebuild_and_without_ha():
    """Works 100% without Home Assistant: cron, one-shot, AgentMail, calendar, webhook."""
    store = InMemoryHouseholdTriggerStore()
    pid_a = str(uuid4())
    pid_b = str(uuid4())
    now = [datetime(2026, 3, 29, 0, 55, tzinfo=timezone.utc)]  # right before DST jump
    delivered: list[tuple[str, str]] = []

    store.add_trigger(
        principal_id=pid_a,
        name="DST Cron",
        trigger_kind="cron",
        cron_expr="30 2 * * *",
        timezone_name="Europe/Amsterdam",
        fire_at=next_cron_fire_utc("30 2 * * *", "Europe/Amsterdam", now[0]),
        action_payload={"message": "Goedemorgen {person_name}"},
        now=now[0],
    )
    store.add_trigger(
        principal_id=pid_a,
        name="Pakketmail",
        trigger_kind="agentmail",
        match_config={"subject_contains": "pakket"},
        action_payload={"message": "Nieuwe pakketmail: {subject}"},
        now=now[0],
    )
    store.add_trigger(
        principal_id=pid_b,
        name="Tandarts melding",
        trigger_kind="calendar",
        match_config={"lead_minutes": 20, "keyword": "tandarts"},
        action_payload={"message": "Over 20 min: {summary}"},
        now=now[0],
    )
    store.add_trigger(
        principal_id=pid_b,
        name="Webhook build",
        trigger_kind="webhook",
        match_config={"topic": "deploy"},
        action_payload={"message": "Webhook {topic} ontvangen"},
        now=now[0],
    )

    mail_inbox = [
        {"message_id": "msg-42", "sender": "postnl@example.test", "subject": "Je pakket komt eraan"},
        {"message_id": "msg-43", "sender": "dhl@example.test", "subject": "Tweede pakket onderweg"},
    ]
    cal_events = {
        pid_b: [
            {"uid": "ev-1", "summary": "Tandarts controle", "start": (now[0] + timedelta(minutes=15)).isoformat()},
            {"uid": "ev-2", "summary": "Tandarts rontgen", "start": (now[0] + timedelta(minutes=18)).isoformat()},
        ]
    }

    def make_engine() -> EvaHeartbeatEngine:
        return EvaHeartbeatEngine(
            store,
            clock=lambda: now[0],
            deliver_fn=lambda tr, txt, ctx: delivered.append((tr.principal_id, txt)) or True,
            agentmail_reader=lambda limit: mail_inbox[:limit],
            agentmail_owner_principal_id=pid_a,
            calendar_reader=lambda p, ts: cal_events.get(p, []),
            mail_poll_interval_seconds=10.0,
        )

    eng1 = make_engine()
    now[0] = datetime(2026, 3, 29, 1, 1, tzinfo=timezone.utc)  # 03:01 CEST (past post-gap 03:00!)
    rep1 = eng1.tick()
    assert rep1.llm_calls == 0
    assert len(rep1.fired) == 5  # 1 cron + 2 agentmail + 2 overlapping calendar events
    wh1 = eng1.ingest_event("webhook", {"topic": "deploy", "event_id": "wh-1"})
    assert len(wh1) == 1

    # Simulate worker restart + second poll interval -> multi-item ring prevents re-fire ping-pong!
    now[0] += timedelta(seconds=15)
    eng2 = make_engine()
    rep2 = eng2.tick()
    assert rep2.fired == ()
    assert eng2.ingest_event("webhook", {"topic": "deploy", "event_id": "wh-1"}) == []
    assert len(delivered) == 6
    assert delivered[0][0] == pid_a
    assert any(p == pid_b and "Tandarts" in txt for p, txt in delivered)


def test_optional_ha_state_hysteresis_and_arrival_prospective_memory():
    store = InMemoryHouseholdTriggerStore()
    pid_lola = str(uuid4())
    now = [datetime(2026, 5, 10, 15, 0, tzinfo=timezone.utc)]
    delivered: list[tuple[str, str]] = []

    from types import SimpleNamespace
    source = SimpleNamespace(condition_binding=lambda entity: entity,
        condition_state=lambda entity, binding: ("on", now[0] - timedelta(seconds=125)))
    engine = EvaHeartbeatEngine(
        store,
        clock=lambda: now[0],
        condition_source=source,
        deliver_fn=lambda tr, txt, ctx: delivered.append((tr.principal_id, txt)) or True,
    )
    register_active_heartbeat(engine)
    try:
        # HA duration hysteresis: window open for 120s
        t_win = store.add_trigger(
            principal_id=pid_lola,
            name="Raam open bij kou",
            trigger_kind="ha_state",
            match_config={"entity_id": "binary_sensor.raam_zolder", "to_state": "on", "for_seconds": 120},
            action_payload={"message": "Zolderraam staat al 2 min open"},
            now=now[0],
        )
        # Prospective memory: remind Lola once she arrives home
        t_arr = store.add_trigger(
            principal_id=pid_lola,
            name="Gymtas herinnering",
            trigger_kind="arrival",
            match_config={"person_name": "lola", "one_shot_on_fire": True},
            action_payload={"message": "Welkom thuis! Vergeet je gymtas niet uit te pakken."},
            now=now[0],
        )

        # Transient open -> close after 30s must NOT fire
        dispatch_ha_state_to_heartbeat(binding="binary_sensor.raam_zolder", changed=now[0].isoformat(),
                                       entity_id="binary_sensor.raam_zolder", old_state="off", new_state="on")
        win_row = store.get_trigger(t_win.trigger_id)
        assert win_row is not None and win_row.pending_since is not None
        now[0] += timedelta(seconds=30)
        assert engine.tick().fired == ()
        dispatch_ha_state_to_heartbeat(binding="binary_sensor.raam_zolder", changed=now[0].isoformat(),
                                       entity_id="binary_sensor.raam_zolder", old_state="on", new_state="off")
        win_row2 = store.get_trigger(t_win.trigger_id)
        assert win_row2 is not None and win_row2.pending_since is None

        # Sustained open for 125s DOES fire once
        dispatch_ha_state_to_heartbeat(binding="binary_sensor.raam_zolder", changed=now[0].isoformat(),
                                       entity_id="binary_sensor.raam_zolder", old_state="off", new_state="on")
        now[0] += timedelta(seconds=125)
        rep = engine.tick()
        assert len(rep.fired) == 1
        assert rep.fired[0].trigger_id == t_win.trigger_id

        # Non-presence light entity turning 'on' must NOT falsely fire Lola's arrival reminder!
        assert engine.ingest_event(
            "ha_state",
            {"entity_id": "light.lola_bedroom", "old_state": "off", "new_state": "on", "person_name": "Lola"},
        ) == []
        arr_row = store.get_trigger(t_arr.trigger_id)
        assert arr_row is not None and arr_row.status == "active"

        # Real person.lola arrival fires once & auto-completes
        fired_arr = engine.ingest_event(
            "ha_state",
            {"entity_id": "person.lola", "old_state": "not_home", "new_state": "home", "person_name": "Lola"},
        )
        assert len(fired_arr) == 1
        arr_done = store.get_trigger(t_arr.trigger_id)
        assert arr_done is not None and arr_done.status == "completed"
        assert len(delivered) == 2
    finally:
        register_active_heartbeat(None)


def _call(arguments: dict) -> ConversationActionCall:
    return ConversationActionCall(call_id="call-1", name=CRONJOB_MANAGE_ACTION, arguments=arguments)


def test_cronjob_manage_tool_scoping_and_validation(tmp_path: Path):
    from eva.application.household_head_settings import HouseholdHeadSettings

    hh = HouseholdHeadSettings(tmp_path)
    # HouseholdHeadSettings auto-seeds Jaap (gezinshoofd) and Lola (gezin); add remote family & guest via public API
    hh.update_member_or_invite(action="upsert_member", target="rem-1", role="familie_extern", display_name="Oma", telegram_user_id=1003)
    hh.update_member_or_invite(action="upsert_member", target="gst-1", role="gast", display_name="Bezoeker", telegram_user_id=1004)
    members_by_name = {m["display_name"]: m["principal_id"] for m in hh.status()["members"]}
    owner_pid = members_by_name["Jaap"]
    lola_pid = members_by_name["Lola"]
    remote_pid = members_by_name["Oma"]
    guest_pid = members_by_name["Bezoeker"]

    store = InMemoryHouseholdTriggerStore()
    now = [datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)]
    tool = CronjobManageConversation(
        store,
        settings_dir=tmp_path,
        agentmail_owner_principal_id=owner_pid,
        clock=lambda: now[0],
    )

    # Guest is fail-closed denied EVEN on a dashboard:* conversation_id!
    assert tool.available_for(_turn(guest_pid)) is False
    # Unknown principal is also fail-closed denied
    assert tool.available_for(_turn(str(uuid4()))) is False

    # Non-owner (gezin & familie_extern) CANNOT create owner AgentMail triggers!
    for non_owner in (lola_pid, remote_pid):
        with pytest.raises(ConversationConflict):
            tool.execute(_turn(non_owner), _call({"action": "add", "trigger_kind": "agentmail", "name": "Spion mail"}))

    # Owner CAN create AgentMail trigger for self
    r_mail = tool.execute(_turn(owner_pid), _call({"action": "add", "trigger_kind": "agentmail", "name": "Facturen"}))
    assert r_mail.output["status"] == "created"

    # Owner can set an arrival reminder targeted at Lola via PersonDirectory
    r_add = tool.execute(
        _turn(owner_pid),
        _call({
            "action": "add",
            "trigger_kind": "arrival",
            "name": "Gymtas voor Lola",
            "target_member": "Lola",
            "message": "Pak je gymtas uit",
        }),
    )
    assert r_add.output["status"] == "created"
    add_trig = r_add.output["trigger"]
    assert isinstance(add_trig, dict)
    assert add_trig["principal_id"] == lola_pid
    lola_tid = str(add_trig["trigger_id"])

    # Remote family can create own cron, CANNOT create ha_state, CANNOT pause Lola's trigger
    r_rem = tool.execute(
        _turn(remote_pid),
        _call({"action": "add", "trigger_kind": "cron", "cron_expr": "0 9 * * *", "name": "Ochtendpil"}),
    )
    assert r_rem.output["status"] == "created"
    rem_trig = r_rem.output["trigger"]
    assert isinstance(rem_trig, dict)
    rem_tid = str(rem_trig["trigger_id"])

    # Pause remote cron, jump 3 days ahead, resume -> recomputes future fire_at (no stale fire!)
    tool.execute(_turn(remote_pid), _call({"action": "pause", "trigger_id": rem_tid}))
    now[0] += timedelta(days=3)
    r_res = tool.execute(_turn(remote_pid), _call({"action": "resume", "trigger_id": rem_tid}))
    res_trig = r_res.output["trigger"]
    assert isinstance(res_trig, dict)
    assert datetime.fromisoformat(str(res_trig["fire_at"])) > now[0]

    with pytest.raises(ConversationConflict):
        tool.execute(_turn(remote_pid), _call({"action": "add", "trigger_kind": "ha_state", "name": "Huis lamp"}))
    with pytest.raises(ConversationConflict):
        tool.execute(_turn(remote_pid), _call({"action": "pause", "trigger_id": lola_tid}))

    # Lola can pause & remove her own trigger
    r_pause = tool.execute(_turn(lola_pid), _call({"action": "pause", "trigger_id": lola_tid}))
    assert r_pause.output["status"] == "paused"
    r_rm = tool.execute(_turn(lola_pid), _call({"action": "remove", "trigger_id": lola_tid}))
    assert r_rm.output["status"] == "removed"

    # Paused member is strictly denied by PersonDirectory RBAC
    hh.update_member_or_invite(action="pause_member", target=remote_pid)
    assert tool.available_for(_turn(remote_pid)) is False
    with pytest.raises(ConversationConflict):
        tool.execute(_turn(remote_pid), _call({"action": "list"}))


def test_runtime_contact_model_shares_heartbeat_tools_with_primary_model() -> None:
    """Regression guard: contact_model must register the exact same conversation_tools (including cronjob_manage)."""
    from pathlib import Path
    import ast

    runtime_src = Path(__file__).resolve().parents[3] / "src" / "eva" / "bootstrap" / "runtime.py"
    tree = ast.parse(runtime_src.read_text(encoding="utf-8"))
    model_tool_exprs: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "PydanticConversationModel":
            for kw in node.keywords:
                if kw.arg == "conversation_tools":
                    model_tool_exprs.append(ast.unparse(kw.value))
    assert len(model_tool_exprs) == 2
    assert model_tool_exprs[0] == model_tool_exprs[1] == "conversation_tools"
    assert "+ heartbeat_tools" in runtime_src.read_text(encoding="utf-8")


def test_arrival_requires_exact_person_and_known_transition():
    def delivered(criteria, payload):
        now = datetime(2026, 3, 29, 1, tzinfo=timezone.utc)
        store = InMemoryHouseholdTriggerStore()
        store.add_trigger(
            principal_id=str(uuid4()), name="Arrival", trigger_kind="arrival",
            match_config=criteria, action_payload={"message": "Welcome"}, now=now,
        )
        engine = EvaHeartbeatEngine(store, deliver_fn=lambda *_: True)
        fired = engine.ingest_event("ha_state", payload, now=now)
        assert len(fired) <= 1
        return bool(fired) and fired[0].delivered

    event = {"entity_id": "person.joann", "old_state": "not_home", "new_state": "home"}
    assert not delivered({"person_name": "ann"}, event)
    assert delivered({"person_name": "joann"}, event)
    assert not delivered({"person_name": "joann", "member_id": "a"}, dict(event, member_id="b"))
    for prior in ("unknown", "unavailable", ""):
        assert not delivered({"person_name": "joann"}, dict(event, old_state=prior))


def test_push_replay_and_new_edge_after_missed_change(monkeypatch):
    from eva.adapters.connectors.home_assistant_events import HomeAssistantEventStream
    from eva.contracts.canonical_json import canonical_sha256

    store = InMemoryHouseholdTriggerStore()
    source = HomeAssistantEventStream(base_url="https://controller.example", token="fixture",
                                      admitted_domains=("binary_sensor",))
    start = datetime(2026, 8, 24, 11, tzinfo=timezone.utc)
    now = [start]
    reads = []
    entity = "binary_sensor.test"
    item = store.add_trigger(principal_id=str(uuid4()), name="Test", trigger_kind="ha_state",
        match_config={"entity_id": entity, "from_state": "on", "to_state": "off",
                      "for_seconds": 120}, now=start)
    second = start + timedelta(seconds=60)

    def state(**kw):
        reads.append(kw["entity_id"])
        return {"entity_id": entity, "state": "off", "last_changed": second.isoformat()}

    def push(at, token="fixture"):
        dispatch_ha_state_to_heartbeat(entity_id=entity, old_state="on", new_state="off",
            binding=canonical_sha256(["wss://controller.example/api/websocket", token, entity]),
            changed=at.isoformat())

    monkeypatch.setattr(source._conditions, "read_entity_state", state)
    engine = EvaHeartbeatEngine(store, clock=lambda: now[0], condition_source=source)
    monkeypatch.setattr("eva.application.eva_heartbeat._ACTIVE_HEARTBEAT", engine)
    push(start, "another")
    assert store.get_trigger(item.trigger_id).pending_since is None
    push(start)
    assert store.get_trigger(item.trigger_id).pending_since == start
    store.set_status(item.trigger_id, "paused", now=start + timedelta(seconds=10))
    store.set_status(item.trigger_id, "active", now=start + timedelta(seconds=20))
    now[0] = start + timedelta(seconds=30)
    push(start + timedelta(seconds=15))
    assert store.get_trigger(item.trigger_id).pending_since is None
    push(now[0])
    now[0] = second
    push(second)
    push(start)
    assert store.get_trigger(item.trigger_id).pending_since == second
    assert not engine.tick(start + timedelta(seconds=120)).fired and not reads
    now[0] = second + timedelta(seconds=120)
    assert len(engine.tick().fired) == 1
    push(second)
    assert store.get_trigger(item.trigger_id).pending_since is None
    assert not engine.tick(now[0] + timedelta(seconds=120)).fired and reads == [entity]


def test_bounded_reads_when_multiple_sensors_fail():
    from types import SimpleNamespace
    store = InMemoryHouseholdTriggerStore()
    start = datetime(2026, 8, 24, 11, tzinfo=timezone.utc)
    reads = []

    def offline(entity, binding):
        reads.append(entity)
        raise TimeoutError

    source = SimpleNamespace(condition_binding=lambda entity: entity, condition_state=offline)
    engine = EvaHeartbeatEngine(store, condition_source=source)
    for n in range(12):
        entity = f"sensor.test{n // 3}"
        store.add_trigger(principal_id=str(uuid4()), name="Test", trigger_kind="ha_state",
            match_config={"entity_id": entity, "to_state": "off", "for_seconds": 5}, now=start)
        engine.ingest_event("ha_state", {"entity_id": entity, "new_state": "off", "old_state": "on"},
                            now=start, binding=entity, changed=start)
    assert not engine.tick(start + timedelta(seconds=6)).fired
    assert reads == ["sensor.test0", "sensor.test1"]
    assert not engine.tick(start + timedelta(seconds=7)).fired
    assert reads == [f"sensor.test{n}" for n in range(4)]


@pytest.fixture
def timers(tmp_path):
    directory = HouseholdHeadSettings(tmp_path)
    directory.update_member_or_invite(action="upsert_member", target="external", role="familie_extern", display_name="Test", telegram_user_id=1003)
    people = directory.status()["members"]
    resident = next(m["principal_id"] for m in people if m["role"] == "gezin")
    head = next(m["principal_id"] for m in people if m["role"] == "gezinshoofd")
    now = datetime(2027, 3, 27, 16, tzinfo=UTC)
    store = InMemoryHouseholdTriggerStore()
    tool = CronjobManageConversation(store, clock=lambda: now, settings_dir=tmp_path)
    return tool, resident, head, now


def test_move_paused_timer_keeps_original_authority_and_payload(timers):
    tool, resident, head, now = timers
    created = tool.execute(_turn(resident), _call(dict(action="add", message="Lezen",
        fire_at=(now + timedelta(hours=2)).isoformat())))
    tid = created.output["trigger"]["trigger_id"]
    tool.execute(_turn(resident), _call(dict(action="pause", trigger_id=tid)))
    old = tool.store.get_trigger(tid)
    args = dict(action="update", trigger_id=tid, fire_at="2027-03-28T08:00", cron_expr=None, message=None)
    validate({k:v for k,v in args.items() if v is not None}, cronjob_descriptor(False).input_schema)
    out = tool.execute(_turn(resident), _call(args)).output
    assert out["status"] == "updated"
    item, = tool.store.list_triggers()
    assert item.fire_at == datetime(2027, 3, 28, 6, tzinfo=UTC)
    assert item.status == "paused" and item.trigger_id == tid
    assert item.principal_id == resident and item.action_payload == old.action_payload
    assert item.match_config == old.match_config
    for extra in [dict(fire_at="2027-03-28T02:30"), dict(message="Andere inhoud"),
                  dict(target_member="*"), dict(trigger_id=str(uuid4())), dict(timezone_name="Bad/Zone")]:
        with pytest.raises(ConversationConflict):
            tool.execute(_turn(resident), _call({**args, **extra}))
    assert tool.store.get_trigger(tid) == item
    assert tool.execute(_turn(head), _call({**args, "fire_at":"2020-01-01T10:00Z"})).output["status"] == "invalid_input"
    assert tool.store.get_trigger(tid) == item


def test_move_recurring_timer_checks_scope_and_inflight_claim(timers):
    tool, resident, head, now = timers
    old = tool.store.add_trigger(principal_id=head, name="Ochtend", trigger_kind="cron",
                                 cron_expr="0 9 * * *", fire_at=now, now=now)
    args = dict(action="update", trigger_id=old.trigger_id, cron_expr="0 8 * * *")
    with pytest.raises(ConversationConflict):
        tool.execute(_turn(resident), _call(args))
    assert tool.execute(_turn(head), _call(args)).output["trigger"]["fire_at"] == "2027-03-28T06:00:00+00:00"
    due = datetime(2027, 3, 28, 6, tzinfo=UTC)
    assert tool.store.claim_due_time_triggers(due, lambda *_: due + timedelta(days=1))
    with pytest.raises(ConversationConflict, match="verwerkt"):
        tool.execute(_turn(head), _call(args))
