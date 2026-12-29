"""Unit & integration tests for Calm 5-Tier Escalation & Implicit-Ignore Bandit (#102)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


from eva.adapters.connectors.telegram import TelegramBotApiAdapter
from eva.adapters.postgres.proactive_feedback import InMemoryProactiveFeedbackStore
from eva.application.calm_escalation import (
    CalmEscalationRouter,
    ChannelAvailability,
    EnvironmentAttentionContext,
    EscalationRequest,
    default_attention_policy,
    format_callback_data,
    parse_callback_data,
)
from eva.application.telegram_ingress import (
    TelegramInboundMessage,
    TelegramIngressWorker,
    TelegramPrincipalBinding,
    TelegramPrincipalBindings,
)
from eva.bootstrap.calm_escalation_runtime import CalmEscalationDispatcher
from eva.operations.doorbell_tts_ring import read_wall_proactive_alerts


def _env(
    now: datetime,
    *,
    resident_present: bool | None = True,
    guest_mode_active: bool = False,
    media_playing: bool = False,
    conversation_silence_seconds: float = 30.0,
    active_voice_session: bool = False,
    notifications_delivered_today: int | None = None,
    channels: ChannelAvailability | None = None,
) -> EnvironmentAttentionContext:
    return EnvironmentAttentionContext(
        now=now,
        resident_present=resident_present,
        guest_mode_active=guest_mode_active,
        media_playing=media_playing,
        conversation_silence_seconds=conversation_silence_seconds,
        active_voice_session=active_voice_session,
        notifications_delivered_today=notifications_delivered_today,
        channels=channels
        or ChannelAvailability(
            has_wall_screen=True,
            has_web_dashboard=True,
            has_telegram=True,
            has_pocket_push=True,
            has_agentmail=True,
            has_voice_satellite=True,
        ),
    )


def test_five_tiers_works_with_and_without_wall_or_smart_home():
    store = InMemoryProactiveFeedbackStore()
    pid = str(uuid4())
    # 11:00 Europe/Amsterdam (CEST = 09:00 UTC) — daytime outside quiet hours
    daytime = datetime(2026, 5, 10, 9, 0, tzinfo=timezone.utc)
    router = CalmEscalationRouter(store, policy=default_attention_policy("Europe/Amsterdam"))

    # Tier 0: Silent digest (0 interruption)
    d0 = router.route(
        EscalationRequest(pid, "digest:news", "Overzicht", "Rustige samenvatting", requested_tier=0),
        _env(daytime),
    )
    assert d0.effective_tier == 0
    assert d0.channels == ("digest",)

    # Tier 1: Morning briefing waits silently on /wand at 07:05 CEST (inside quiet hours ending 07:30!)
    morning_0705 = datetime(2026, 5, 10, 5, 5, tzinfo=timezone.utc)
    d1_wall = router.route(
        EscalationRequest(
            pid, "morning_briefing", "Goedemorgen", "3 afspraken vandaag",
            requested_tier=1, wait_until_greeted=True,
        ),
        _env(morning_0705),
    )
    assert d1_wall.effective_tier == 1
    assert d1_wall.channels == ("wall_card",)
    assert d1_wall.wait_until_greeted is True

    # Without wall screen or smart home: Tier 1 falls back to web_card; Tier 2 routes to Telegram / Pocket / AgentMail
    no_hw = ChannelAvailability(
        has_wall_screen=False,
        has_web_dashboard=True,
        has_telegram=True,
        has_pocket_push=True,
        has_agentmail=True,
        has_voice_satellite=False,
    )
    d1_nowall = router.route(
        EscalationRequest(pid, "cal:info", "Agenda", "Straks meeting", requested_tier=1),
        _env(daytime, channels=no_hw),
    )
    assert d1_nowall.effective_tier == 1
    assert d1_nowall.channels == ("web_card",)

    # Tier 2 without Telegram falls back cleanly to Pocket Push, then AgentMail
    pocket_only = ChannelAvailability(has_wall_screen=False, has_web_dashboard=False, has_pocket_push=True)
    d2_pocket = router.route(
        EscalationRequest(pid, "pkg:dhl", "Pakket", "DHL onderweg", requested_tier=2),
        _env(daytime, channels=pocket_only),
    )
    assert d2_pocket.effective_tier == 2
    assert d2_pocket.channels == ("pocket_push",)

    mail_only = ChannelAvailability(has_wall_screen=False, has_web_dashboard=False, has_agentmail=True)
    d2_mail = router.route(
        EscalationRequest(pid, "pkg:mail", "Pakket", "Mail digest", requested_tier=2),
        _env(daytime, channels=mail_only),
    )
    assert d2_mail.effective_tier == 2
    assert d2_mail.channels == ("agentmail",)

    # Tier 3: Voice prompt allowed ONLY when time_sensitive + present + no guest + no media + >=20s silence
    d3_ok = router.route(
        EscalationRequest(pid, "door:left_open", "Deur open", "De voordeur staat nog open. Sluiten?", requested_tier=3, time_sensitive=True),
        _env(daytime, resident_present=True, media_playing=False, conversation_silence_seconds=25.0),
    )
    assert d3_ok.effective_tier == 3
    assert d3_ok.channels == ("voice",)

    # Tier 3 demotes to Tier 2 when media is playing or conversation silence < 20s or active voice session
    d3_media = router.route(
        EscalationRequest(pid, "door:left_open", "Deur open", "Sluiten?", requested_tier=3, time_sensitive=True),
        _env(daytime, media_playing=True),
    )
    assert d3_media.effective_tier == 2
    assert d3_media.channels == ("telegram",)
    assert "media_playing" in d3_media.reason

    d3_talk = router.route(
        EscalationRequest(pid, "door:left_open", "Deur open", "Sluiten?", requested_tier=3, time_sensitive=True),
        _env(daytime, conversation_silence_seconds=8.0),
    )
    assert d3_talk.effective_tier == 2
    assert "conversation_active" in d3_talk.reason

    # Tier 4: Safety override ignores quiet hours (03:00), daily budget, guest mode, media playing!
    night_0300 = datetime(2026, 5, 10, 1, 0, tzinfo=timezone.utc)
    d4 = router.route(
        EscalationRequest(
            pid, "alarm:smoke", "Rookmelder", "Rook gedetecteerd op zolder!",
            requested_tier=2, device_class="smoke",
        ),
        _env(night_0300, guest_mode_active=True, media_playing=True, notifications_delivered_today=99),
    )
    assert d4.effective_tier == 4
    assert d4.suppressed is False
    assert "voice" in d4.channels and "wall_card" in d4.channels and "telegram" in d4.channels


def test_guest_mode_shields_shared_screens_and_speakers_strictly():
    store = InMemoryProactiveFeedbackStore()
    pid = str(uuid4())
    daytime = datetime(2026, 5, 10, 10, 0, tzinfo=timezone.utc)
    router = CalmEscalationRouter(store, policy=default_attention_policy("Europe/Amsterdam"))

    # Tier 1 + guest_mode -> reroutes privately to Telegram (never wall_card!)
    d1 = router.route(
        EscalationRequest(pid, "cal:priv", "Privé afspraak", "Tandarts", requested_tier=1),
        _env(daytime, guest_mode_active=True),
    )
    assert d1.effective_tier == 2
    assert d1.channels == ("telegram",)
    assert "wall_card" not in d1.channels

    # Tier 1 + guest_mode with ONLY wall/web (no private channel) -> strictly suppressed to digest
    wall_only = ChannelAvailability(has_wall_screen=True, has_web_dashboard=True, has_telegram=False)
    d1_sup = router.route(
        EscalationRequest(pid, "cal:priv", "Privé afspraak", "Tandarts", requested_tier=1),
        _env(daytime, guest_mode_active=True, channels=wall_only),
    )
    assert d1_sup.suppressed is True
    assert d1_sup.effective_tier == 0
    assert d1_sup.channels == ("digest",)

    # Tier 3 + guest_mode -> never voice, reroutes to private Telegram
    d3 = router.route(
        EscalationRequest(pid, "task:urgent", "Herinnering", "Medicijn", requested_tier=3, time_sensitive=True),
        _env(daytime, guest_mode_active=True),
    )
    assert d3.effective_tier == 2
    assert d3.channels == ("telegram",)


def test_implicit_ignore_bandit_exponential_backoff_demotion_and_reset():
    store = InMemoryProactiveFeedbackStore()
    pid_jaap = str(uuid4())
    pid_lola = str(uuid4())
    t0 = datetime(2026, 5, 10, 9, 0, tzinfo=timezone.utc)
    router = CalmEscalationRouter(store, policy=default_attention_policy("Europe/Amsterdam"))

    req = EscalationRequest(pid_jaap, "suggest:lights", "Lampen", "Zolderlamp uit?", requested_tier=2, expires_after_seconds=600)

    # 1st delivery expires ignored (streak = 1 -> still normal tier)
    d1 = router.route(req, _env(t0))
    assert d1.effective_tier == 2
    router.record_delivery(req, d1, now=t0)

    # 2nd delivery after 1st expired -> expires ignored (streak = 2 -> 24h backoff + tier_penalty=1!)
    t1 = t0 + timedelta(hours=2)
    d2 = router.route(req, _env(t1))
    assert d2.effective_tier == 2
    router.record_delivery(req, d2, now=t1)

    # Advance 2 hours past 2nd expiry -> BOTH expired -> 24h backoff active!
    t2 = t1 + timedelta(hours=2)
    d3_blocked = router.route(req, _env(t2))
    assert d3_blocked.suppressed is True
    assert d3_blocked.reason == "implicit_ignore_backoff"
    assert d3_blocked.consecutive_ignores == 2
    assert d3_blocked.tier_penalty == 1
    assert d3_blocked.backoff_until == (t1 + timedelta(seconds=600) + timedelta(hours=24))

    # Suppressed delivery must NOT write an ignore record or inflate streak
    assert router.record_delivery(req, d3_blocked, now=t2) is None

    # After 24h backoff passes: tier is automatically demoted from 2 -> 1 (wall_card)!
    t3 = t1 + timedelta(hours=25)
    d3_demoted = router.route(req, _env(t3))
    assert d3_demoted.suppressed is False
    assert d3_demoted.effective_tier == 1
    assert d3_demoted.channels == ("wall_card",)
    router.record_delivery(req, d3_demoted, now=t3)

    # 3rd consecutive ignore -> 72h backoff + tier_penalty=2!
    t4 = t3 + timedelta(hours=2)
    d4_blocked = router.route(req, _env(t4))
    assert d4_blocked.suppressed is True
    assert d4_blocked.consecutive_ignores == 3
    assert d4_blocked.tier_penalty == 2
    assert d4_blocked.backoff_until == (t3 + timedelta(seconds=600) + timedelta(hours=72))

    # Lola's own bandit state for the SAME topic is completely isolated from Jaap's!
    d_lola = router.route(
        EscalationRequest(pid_lola, "suggest:lights", "Lampen", "Lamp uit?", requested_tier=2),
        _env(t4),
    )
    assert d_lola.suppressed is False
    assert d_lola.effective_tier == 2

    # Cross-principal action spoof: Lola CANNOT click Jaap's notification button!
    assert router.record_action(d3_demoted.notification_id, principal_id=pid_lola, action="execute", now=t4) is None

    # Jaap clicking [Uitvoeren] resets streak & backoff completely!
    acted = router.record_action(d3_demoted.notification_id, principal_id=pid_jaap, action="execute", now=t4)
    assert acted is not None and acted.outcome == "executed"
    d_reset = router.route(req, _env(t4 + timedelta(minutes=5)))
    assert d_reset.suppressed is False
    assert d_reset.effective_tier == 2
    assert d_reset.consecutive_ignores == 0

    # [Niet meer melden] mutes topic, EXCEPT Tier 4 safety override still breaks through!
    router.record_delivery(req, d_reset, now=t4 + timedelta(minutes=5))
    muted = router.record_action(d_reset.notification_id, principal_id=pid_jaap, action="mute", now=t4 + timedelta(minutes=6))
    assert muted is not None and muted.outcome == "muted"
    d_muted = router.route(req, _env(t4 + timedelta(days=30)))
    assert d_muted.suppressed is True and d_muted.reason == "topic_muted"

    d_safety = router.route(
        EscalationRequest(pid_jaap, "suggest:lights", "Brand!", "Rook!", requested_tier=4, is_safety_override=True),
        _env(t4 + timedelta(minutes=10)),
    )
    assert d_safety.effective_tier == 4 and d_safety.suppressed is False
    # Tier 4 safety delivery must NOT wipe active mute or Bandit backoff!
    router.record_delivery(
        EscalationRequest(pid_jaap, "suggest:lights", "Brand!", "Rook!", requested_tier=4, is_safety_override=True),
        d_safety,
        now=t4 + timedelta(minutes=10),
    )
    d_still_muted = router.route(req, _env(t4 + timedelta(days=31)))
    assert d_still_muted.suppressed is True and d_still_muted.reason == "topic_muted"

    # Quiet-hours exemption for wait_until_greeted must NOT escalate to Telegram in guest_mode or without screens
    night_0300 = datetime(2026, 5, 10, 1, 0, tzinfo=timezone.utc)
    d_qh_guest = router.route(
        EscalationRequest(pid_lola, "brief:am", "Briefing", "Overzicht", requested_tier=1, wait_until_greeted=True),
        _env(night_0300, guest_mode_active=True),
    )
    assert d_qh_guest.suppressed is True and d_qh_guest.reason == "quiet_hours"
    d_qh_noscreen = router.route(
        EscalationRequest(pid_lola, "brief:am", "Briefing", "Overzicht", requested_tier=1, wait_until_greeted=True),
        _env(night_0300, channels=ChannelAvailability(has_wall_screen=False, has_web_dashboard=False, has_telegram=True)),
    )
    assert d_qh_noscreen.suppressed is True and d_qh_noscreen.reason == "quiet_hours"


def test_multi_person_telegram_inline_callbacks_and_wall_cards(tmp_path: Path):
    from eva.application.household_head_settings import HouseholdHeadSettings

    hh = HouseholdHeadSettings(tmp_path)
    hh.update_member_or_invite(action="upsert_member", target="oma-1", role="familie_extern", display_name="Oma", telegram_user_id=55003)
    members = {m["display_name"]: m for m in hh.status()["members"]}
    jaap_pid = members["Jaap"]["principal_id"]
    lola_pid = members["Lola"]["principal_id"]
    oma_pid = members["Oma"]["principal_id"]
    # Give Lola a valid Telegram ID for personal Tier 2 routing
    hh.update_member_or_invite(action="upsert_member", target=lola_pid, role="gezin", display_name="Lola", telegram_user_id=55002)

    sent_inline: list[dict[str, Any]] = []

    class _FakeApi:
        def send_inline_message(self, chat_id, text, *, buttons, disable_notification=True):
            sent_inline.append({"chat_id": chat_id, "text": text, "buttons": buttons, "silent": disable_notification})
            return f"telegram:{chat_id}:101"

    class _FakeDelivery:
        _api = _FakeApi()

    store = InMemoryProactiveFeedbackStore()
    now = datetime(2026, 5, 10, 10, 0, tzinfo=timezone.utc)
    router = CalmEscalationRouter(store, policy=default_attention_policy("Europe/Amsterdam"), clock=lambda: now)
    dispatcher = CalmEscalationDispatcher(
        router,
        settings_dir=tmp_path,
        runtime_root=tmp_path,
        proactive_delivery=_FakeDelivery(),
        clock=lambda: now,
    )

    # 1. Dispatch Tier 2 to Lola (non-owner gezin!) AND Oma (familie_extern!) -> real inline buttons!
    dec_lola, ok_lola = dispatcher.dispatch(
        EscalationRequest(lola_pid, "school:gym", "Gymtas", "Vergeet je gymtas niet", requested_tier=2),
        env_override=_env(now),
    )
    dec_oma, ok_oma = dispatcher.dispatch(
        EscalationRequest(oma_pid, "visit:coffee", "Koffie", "Zondag koffie bij Jaap?", requested_tier=2),
        env_override=_env(now),
    )
    assert ok_lola is True and ok_oma is True
    assert [m["chat_id"] for m in sent_inline] == ["55002", "55003"]
    assert len(sent_inline[0]["buttons"][0]) == 3
    cb_lola_exec = sent_inline[0]["buttons"][0][0]["callback_data"]
    assert parse_callback_data(cb_lola_exec) == ("execute", dec_lola.notification_id)
    assert format_callback_data("mute", dec_oma.notification_id).startswith("pf:mute:")

    # 2. Dispatch Tier 1 wall card + Tier 4 safety override -> verify guest_mode filters Tier 1 but keeps Tier 4!
    dec_card, ok_card = dispatcher.dispatch(
        EscalationRequest(jaap_pid, "brief:am", "Ochtendbriefing", "Zon en 2 afspraken", requested_tier=1, wait_until_greeted=True),
        env_override=_env(now),
    )
    assert ok_card is True
    assert len(read_wall_proactive_alerts(tmp_path, since_ms=0, guest_mode=False)) == 1
    assert read_wall_proactive_alerts(tmp_path, since_ms=0, guest_mode=True) == []

    dec_safe, ok_safe = dispatcher.dispatch(
        EscalationRequest(jaap_pid, "alarm:water", "Waterlekkage", "Water bij wasmachine!", requested_tier=4, device_class="moisture"),
        env_override=_env(now, guest_mode_active=True),
    )
    assert ok_safe is True and dec_safe.effective_tier == 4
    guest_visible = read_wall_proactive_alerts(tmp_path, since_ms=0, guest_mode=True)
    assert len(guest_visible) == 1 and guest_visible[0]["notification_id"] == dec_safe.notification_id

    # Clicking [Uitvoeren] on wall card removes it from proactive-inbox.json & records executed
    act_res = dispatcher.handle_feedback_action(dec_card.notification_id, principal_id=jaap_pid, action="execute", now=now)
    assert act_res["ok"] is True and act_res["outcome"] == "executed"
    assert all(a["notification_id"] != dec_card.notification_id for a in read_wall_proactive_alerts(tmp_path, since_ms=0))

    # 3. Inbound Telegram callback_query parsing + fail-closed TelegramIngressWorker routing
    raw_cb_update = [
        {
            "update_id": 901,
            "callback_query": {
                "id": "cbq-1",
                "from": {"id": 55002},
                "message": {"message_id": 101, "date": int(now.timestamp()), "chat": {"id": 55002}},
                "data": cb_lola_exec,
            },
        },
        {
            "update_id": 902,
            "callback_query": {
                "id": "cbq-spoof",
                "from": {"id": 55003},
                "message": {"message_id": 101, "date": int(now.timestamp()), "chat": {"id": 55003}},
                "data": cb_lola_exec,  # Oma trying to click Lola's button!
            },
        },
    ]
    parsed = TelegramBotApiAdapter._parse_updates(raw_cb_update)
    assert len(parsed) == 2
    assert parsed[0].callback_query_id == "cbq-1" and parsed[0].callback_data == cb_lola_exec

    answered: list[tuple[str, str]] = []
    cleared: list[tuple[str, int]] = []
    rejected_reasons: list[tuple[int, str]] = []

    class _FakeProvider:
        def poll(self, *, offset: int):
            return parsed

        def send_reply(self, message, text):
            return "unused"

        def answer_callback_query(self, cb_id: str, text: str = "") -> bool:
            answered.append((cb_id, text))
            return True

        def clear_inline_keyboard(self, chat_id: str, message_id: int) -> bool:
            cleared.append((chat_id, message_id))
            return True

    class _FakeStore:
        def next_offset(self) -> int:
            return 0

        def reject(self, message: TelegramInboundMessage, *, reason: str) -> str:
            rejected_reasons.append((message.update_id, reason))
            return "ok"

    bindings = TelegramPrincipalBindings(
        (
            TelegramPrincipalBinding(55002, lola_pid, ("55002",)),
            TelegramPrincipalBinding(55003, oma_pid, ("55003",)),
        )
    )
    worker = TelegramIngressWorker(
        _FakeProvider(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        _FakeStore(),  # type: ignore[arg-type]
        bindings,
        callback_handler=dispatcher.make_telegram_callback_handler(),
    )
    worker.run_once()
    assert answered[0] == ("cbq-1", "Uitgevoerd.")
    assert cleared == [("55002", 101)]  # Only Lola's own button cleared!
    assert "iemand anders" in answered[1][1]  # Oma's spoof attempt rejected!
    assert rejected_reasons == [(901, "callback_query_handled"), (902, "callback_query_handled")]
    got_lola = store.get_by_notification_id(dec_lola.notification_id)
    assert got_lola is not None and got_lola.outcome == "executed"

    # 4. Real PostgresTelegramIngressStore.reject allowlist accepts both callback reasons
    from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore

    class _DummyTimeline:
        def create_thread(self, **_kwargs):
            return None

    pg_ingress = object.__new__(PostgresTelegramIngressStore)
    pg_ingress._timeline = _DummyTimeline()  # type: ignore[assignment]
    assert pg_ingress.reject(parsed[0], reason="callback_query_handled") == "rejected"
    assert pg_ingress.reject(parsed[1], reason="callback_not_authorized") == "rejected"

    # 5. Inline-mode callback_query (no message) + oversized data parses safely without crashing poll()
    inline_cb = TelegramBotApiAdapter._parse_updates(
        [{"update_id": 903, "callback_query": {"id": "cbq-inline", "from": {"id": 55002}, "data": "x" * 400}}]
    )
    assert len(inline_cb) == 1 and inline_cb[0].chat_id == "0" and len(inline_cb[0].callback_data or "") == 256

    # 6. Browser snapshot strips principal_id; /wand endpoint blocks IDOR on Telegram-only IDs & allows Tier 4 in guest mode
    from eva.bootstrap.calm_escalation_runtime import (
        handle_wall_proactive_action_cross_process,
        register_active_escalation_dispatcher,
    )

    assert all("principal_id" not in a for a in read_wall_proactive_alerts(tmp_path, since_ms=0, guest_mode=False))
    register_active_escalation_dispatcher(dispatcher)
    try:
        # Telegram-only notification (not in proactive-inbox.json) CANNOT be acted on from /wand!
        idor_res = handle_wall_proactive_action_cross_process(
            runtime_root=tmp_path, mp_dir=tmp_path, notification_id=dec_oma.notification_id, action="mute"
        )
        assert idor_res["ok"] is False
        assert store.get_by_notification_id(dec_oma.notification_id).outcome == "pending"  # type: ignore[union-attr]

        # Enable guest_mode -> Tier 4 safety card CAN still be dismissed from /wand!
        (tmp_path / "work").mkdir(parents=True, exist_ok=True)
        (tmp_path / "work" / "appliance-state.json").write_text('{"guest_mode_active": true}', encoding="utf-8")
        safe_res = handle_wall_proactive_action_cross_process(
            runtime_root=tmp_path, mp_dir=tmp_path, notification_id=dec_safe.notification_id, action="dismiss"
        )
        assert safe_res["ok"] is True
    finally:
        register_active_escalation_dispatcher(None)


def test_only_requested_private_timer_can_use_telegram_after_daily_budget():
    from dataclasses import replace

    router = CalmEscalationRouter(InMemoryProactiveFeedbackStore())
    day = datetime(2026, 5, 10, 9, tzinfo=UTC)
    env = _env(day, notifications_delivered_today=12)
    timer = EscalationRequest(str(uuid4()), "timer", "Timer", "Klaar", requested_by_recipient=True,
                              action_payload={"personal_timer": True, "private_reminder": True})
    decision = router.route(timer, env)
    assert decision.channels == ("telegram",) and not decision.suppressed
    for request in (
        replace(timer, requested_by_recipient=False),
        replace(timer, action_payload={"personal_timer": True, "private_reminder": 1}),
        replace(timer, requested_tier=1),
    ):
        assert router.route(request, env).reason == "daily_notification_budget"
    quiet = replace(env, now=day.replace(hour=22))
    assert router.route(timer, quiet).reason == "quiet_hours"
    alert = router.route(replace(timer, device_class=" SMOKE "), quiet)
    assert alert.effective_tier == 4 and alert.channels == ("voice", "wall_card", "telegram", "pocket_push", "agentmail")
