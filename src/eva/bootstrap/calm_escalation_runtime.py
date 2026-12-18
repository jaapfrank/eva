"""Runtime wiring for Calm 5-Tier Escalation & Implicit-Ignore Bandit (#102).

Connects `CalmEscalationRouter` + `PostgresProactiveFeedbackStore` to:
  - `EvaHeartbeatEngine` (multi-person delivery across `/wand`, Web/Pocket,
    Telegram inline keyboards, AgentMail & wake-wordless voice prompts),
  - `TelegramIngressWorker` (`callback_query` button presses verified per `principal_id`),
  - `/wand` & Web dashboard 1-tap action chips (`POST .../proactive/action`).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from threading import Lock
from typing import Any, Callable

import sqlalchemy as sa

from eva.adapters.postgres.proactive_feedback import (
    FeedbackScope,
    PostgresProactiveFeedbackStore,
    ProactiveFeedbackStore,
)
from eva.application.calm_escalation import (
    CalmEscalationRouter,
    ChannelAvailability,
    EnvironmentAttentionContext,
    EscalationDecision,
    EscalationRequest,
    default_attention_policy,
    parse_callback_data,
)
from eva.operations.doorbell_tts_ring import (
    append_wall_proactive_alert,
    dismiss_wall_proactive_alert,
    read_wall_proactive_alerts,
)

LOGGER = logging.getLogger(__name__)
_ACTIVE_DISPATCHER_LOCK = Lock()
_ACTIVE_DISPATCHER: "CalmEscalationDispatcher | None" = None
_ACK_MESSAGES_NL: dict[str, str] = {
    "execute": "Uitgevoerd.",
    "snooze": "Prima, ik stel dit even uit.",
    "dismiss": "Melding weggehaald.",
    "mute": "Begrepen, ik meld dit niet meer.",
}


def register_active_escalation_dispatcher(dispatcher: "CalmEscalationDispatcher | None") -> None:
    global _ACTIVE_DISPATCHER
    with _ACTIVE_DISPATCHER_LOCK:
        _ACTIVE_DISPATCHER = dispatcher


def get_active_escalation_dispatcher() -> "CalmEscalationDispatcher | None":
    with _ACTIVE_DISPATCHER_LOCK:
        return _ACTIVE_DISPATCHER


def _is_private_chat_id(raw: object) -> bool:
    s = str(raw or "").strip()
    return s.isascii() and s.isdigit() and int(s) > 0


def is_guest_mode_active(mp_dir: Path, runtime_root: Path) -> bool:
    """Fail-closed guest-mode check across appliance-state, household-head, HA headless & biometric shield."""
    try:
        from eva.operations.ha_headless_pairing import is_headless_ha_blocked

        if is_headless_ha_blocked(runtime_root):
            return True
    except Exception:
        pass
    try:
        from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir

        if is_guest_mode_active_in_mp_dir(mp_dir):
            return True
    except Exception:
        pass
    try:
        state_file = runtime_root / "work" / "appliance-state.json"
        if state_file.is_file() and not state_file.is_symlink():
            doc = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                living = doc.get("living")
                if bool(doc.get("guest_mode_active")) or (isinstance(living, dict) and bool(living.get("guest_mode"))):
                    return True
    except Exception:
        pass
    try:
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            if HoloStageManager(mp_dir).biometrics.is_privacy_shield_active()[0]:
                return True
    except Exception:
        pass
    return False


def resolve_active_member_telegram_chat_id(
    principal_id: str,
    *,
    settings_dir: Path,
    telegram_bindings_file: str | None = None,
) -> tuple[bool, str | None]:
    """Verify `principal_id` is an active household/remote member and return private Telegram chat ID."""
    clean_pid = str(principal_id or "").strip()
    if not clean_pid:
        return False, None
    member_row: dict[str, Any] | None = None
    try:
        from eva.application.household_head_settings import HouseholdHeadSettings

        hh = HouseholdHeadSettings(settings_dir)
        if not hh.state_file.is_file():
            return False, None
        for m in (hh.status() or {}).get("members") or []:
            if isinstance(m, dict) and str(m.get("principal_id") or "").strip() == clean_pid:
                member_row = m
                break
    except Exception:
        return False, None
    if (
        member_row is None
        or str(member_row.get("status") or "") != "active"
        or str(member_row.get("role") or "") not in ("gezinshoofd", "gezin", "familie_extern")
    ):
        return False, None
    if telegram_bindings_file:
        try:
            from eva.adapters.credentials.telegram_bindings import load_principal_bindings

            uid = member_row.get("telegram_user_id")
            if type(uid) is not int or uid <= 0:
                return False, None
            matches = [b for b in load_principal_bindings(telegram_bindings_file).bindings
                       if b.principal_id == clean_pid]
            if (len(matches) != 1 or matches[0].telegram_user_id != uid
                    or not matches[0].principal_binding_id
                    or matches[0].principal_binding_id != member_row.get("principal_binding_id")
                    or str(uid) not in matches[0].allowed_chat_ids):
                return False, None
            return True, str(uid)
        except Exception:
            # Never revive an old destination after removal or revocation.
            return False, None
    uid = member_row.get("telegram_user_id")
    if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
        return True, str(uid)
    return True, None


def _verified_receipt(receipt: Any, chat_id: str) -> bool:
    prefix = f"telegram:{chat_id}:"
    if not isinstance(receipt, str) or not receipt.startswith(prefix):
        return False
    message_id = receipt[len(prefix):]
    return message_id.isascii() and message_id.isdigit() and not message_id.startswith("0")


def send_private_telegram(
    delivery: Any, chat_id: str, text: str, *, silent: bool, buttons: list[list[dict[str, str]]] | None = None,
) -> bool:
    """Accept only a verified message ID for the resolved private recipient."""
    if not _is_private_chat_id(chat_id) or not text.strip():
        return False
    api = getattr(delivery, "_api", None)
    send_inline = getattr(api, "send_inline_message", None)
    if buttons and callable(send_inline):
        try:
            receipt = send_inline(chat_id, text, buttons=buttons, disable_notification=silent)
        except Exception:
            return False
        return _verified_receipt(receipt, chat_id)
    try:
        receipt = delivery.deliver_text(text, expected_chat_id=chat_id)
    except RuntimeError as exc:
        # Only this exact *pre-send* owner check permits a separate member send.
        send = getattr(api, "_call", None)
        if str(exc) != "saved Telegram destination differs from verified owner" or not callable(send):
            return False
        try:
            res = send(
                "sendMessage", {"chat_id": chat_id, "disable_notification": silent, "text": text},
                timeout_seconds=10, maximum_response_bytes=65_536,
            )
        except Exception:
            return False
        if not isinstance(res, dict):
            return False
        chat = res.get("chat")
        return (
            isinstance(chat, dict) and chat.get("type") == "private"
            and type(chat.get("id")) is int and str(chat["id"]) == chat_id
            and type(res.get("message_id")) is int and res["message_id"] > 0
            and res.get("text") == text
        )
    except Exception:
        return False
    return _verified_receipt(receipt, chat_id)


class CalmEscalationDispatcher:
    """Multi-channel dispatcher executing `CalmEscalationRouter` decisions."""

    def __init__(
        self,
        router: CalmEscalationRouter,
        *,
        settings_dir: Path,
        runtime_root: Path,
        proactive_delivery: Any = None,
        telegram_bindings_file: str | None = None,
        web_push_sender: Callable[[str, str, str, str], bool] | None = None,
        agentmail_sender: Callable[[str, str, str, str], bool] | None = None,
        voice_prompt_sender: Callable[[str, str, str, EscalationDecision], bool] | None = None,
        environment_probe: Callable[[str, datetime], EnvironmentAttentionContext] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.router = router
        self._settings_dir = Path(settings_dir)
        self._runtime_root = Path(runtime_root)
        self._proactive_delivery = proactive_delivery
        self._telegram_bindings_file = telegram_bindings_file
        self._web_push_sender = web_push_sender
        self._agentmail_sender = agentmail_sender
        self._voice_prompt_sender = voice_prompt_sender
        self._environment_probe = environment_probe
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def build_environment(self, principal_id: str, now: datetime) -> EnvironmentAttentionContext:
        if self._environment_probe is not None:
            return self._environment_probe(principal_id, now)
        guest = is_guest_mode_active(self._settings_dir, self._runtime_root)
        active_member, chat_id = resolve_active_member_telegram_chat_id(
            principal_id, settings_dir=self._settings_dir, telegram_bindings_file=self._telegram_bindings_file
        )
        has_wall = (self._settings_dir / "wall-dashboard-state.json").is_file()
        return EnvironmentAttentionContext(
            now=now,
            guest_mode_active=guest,
            channels=ChannelAvailability(
                has_wall_screen=has_wall,
                has_web_dashboard=True,
                has_telegram=bool(active_member and chat_id and self._proactive_delivery is not None),
                has_pocket_push=self._web_push_sender is not None,
                has_agentmail=self._agentmail_sender is not None,
                has_voice_satellite=self._voice_prompt_sender is not None or has_wall,
            ),
        )

    def _send_telegram(self, principal_id: str, title: str, body: str, decision: EscalationDecision, *, fire=None) -> bool:
        if self._proactive_delivery is None:
            return False
        active_member, chat_id = resolve_active_member_telegram_chat_id(
            principal_id, settings_dir=self._settings_dir, telegram_bindings_file=self._telegram_bindings_file
        )
        if not active_member or not chat_id:
            return False
        if fire:
            from eva.adapters.postgres.private_postponement import delivery_key
            if decision.notification_id != delivery_key(fire, chat_id, timer=decision.notification_id.startswith("pft_"),
                    requested=decision.notification_id.startswith("pft_s_")):
                return False
        text = f"{title}\n{body}".strip() if title and title.lower() not in body.lower() else body
        buttons = [[{"text": a["label"], "callback_data": a["callback_data"]} for a in decision.actions]] if decision.actions else []
        return send_private_telegram(
            self._proactive_delivery, chat_id, text[:4096], silent=decision.effective_tier < 4, buttons=buttons
        )

    def _send_wall_card(
        self, principal_id: str, title: str, body: str, decision: EscalationDecision,
        *, chime: bool = False, open_followup_mic: bool = False,
    ) -> bool:
        try:
            kind = "safety_override" if decision.effective_tier == 4 else ("voice_prompt" if chime else "escalation_card")
            append_wall_proactive_alert(
                self._settings_dir, title=title or "Eva", text=body, kind=kind,
                notification_id=decision.notification_id, principal_id=principal_id,
                topic_key=decision.topic_key, tier=decision.effective_tier,
                wait_until_greeted=decision.wait_until_greeted, actions=decision.actions,
                chime=chime, open_followup_mic=open_followup_mic,
            )
            return True
        except Exception as exc:
            LOGGER.warning("CalmEscalation wall card write failed: %s", exc)
            return False

    def dispatch(
        self, request: EscalationRequest, *, env_override: EnvironmentAttentionContext | None = None
    ) -> tuple[EscalationDecision, bool]:
        now = env_override.now if env_override is not None else self._clock()
        env = env_override if env_override is not None else self.build_environment(request.principal_id, now)
        if request.action_payload.get("private_reminder") is True:
            # A member's reminders must never fall back to a shared card or speaker.
            env = replace(env, channels=ChannelAvailability(has_telegram=env.channels.has_telegram,
                                                            has_web_dashboard=False))
        decision = self.router.route(request, env)
        if decision.suppressed or decision.effective_tier == 0:
            return decision, False
        any_sent = False
        wall_written = False
        if request.action_payload.get("private_reminder") is True:
            from eva.application.calm_escalation import format_callback_data
            from eva.adapters.postgres.private_postponement import delivery_key
            token = request.action_payload.get("private_fire")
            if decision.channels != ("telegram",) or not token:
                return decision, False
            active, chat_id = resolve_active_member_telegram_chat_id(
                request.principal_id, settings_dir=self._settings_dir,
                telegram_bindings_file=self._telegram_bindings_file)
            if not active or not chat_id:
                return decision, False
            timer = request.action_payload.get("personal_timer") is True
            key = delivery_key(token, chat_id, timer=timer,
                               requested=request.requested_by_recipient or request.requested_timer_return)
            buttons = [("dismiss", "Sluiten")]
            if timer:
                buttons.insert(0, ("snooze", "Over 15 min"))
            else:
                buttons.append(("mute", "Niet meer melden"))
            decision = replace(decision, notification_id=key, actions=tuple(
                {"action": action, "label": label, "callback_data": format_callback_data(action, key)}
                for action, label in buttons))
        for channel in decision.channels:
            if channel in ("wall_card", "web_card"):
                if not wall_written:
                    sent_wall = self._send_wall_card(request.principal_id, request.title, request.body, decision)
                    wall_written = sent_wall
                    any_sent = sent_wall or any_sent
            elif channel == "telegram":
                any_sent = self._send_telegram(request.principal_id, request.title, request.body, decision,
                                               fire=request.action_payload.get("private_fire")) or any_sent
            elif channel == "pocket_push" and self._web_push_sender is not None:
                try:
                    any_sent = bool(self._web_push_sender(request.principal_id, request.title, request.body, decision.notification_id)) or any_sent
                except Exception as exc:
                    LOGGER.warning("CalmEscalation pocket_push failed: %s", exc)
            elif channel == "agentmail" and self._agentmail_sender is not None:
                try:
                    any_sent = bool(self._agentmail_sender(request.principal_id, request.title, request.body, decision.notification_id)) or any_sent
                except Exception as exc:
                    LOGGER.warning("CalmEscalation agentmail failed: %s", exc)
            elif channel == "voice":
                if self._voice_prompt_sender is not None:
                    try:
                        if self._voice_prompt_sender(request.principal_id, request.title, request.body, decision):
                            any_sent = True
                            continue
                    except Exception as exc:
                        LOGGER.warning("CalmEscalation voice prompt failed: %s", exc)
                if not wall_written:
                    sent_wall = self._send_wall_card(
                        request.principal_id, request.title, request.body, decision,
                        chime=True, open_followup_mic=(decision.effective_tier == 3),
                    )
                    wall_written = sent_wall
                    any_sent = sent_wall or any_sent
        if any_sent:
            try:
                self.router.record_delivery(request, decision, now=now)
            except Exception as exc:
                LOGGER.warning("CalmEscalation feedback persist failed: %s", exc)
        return decision, any_sent

    def handle_feedback_action(
        self, notification_id: str, *, principal_id: str, action: str, now: datetime | None = None
    ) -> dict[str, Any]:
        clean_action = str(action or "").strip().lower()
        try:
            updated = self.router.record_action(notification_id, principal_id=principal_id, action=clean_action, now=now or self._clock())
        except ValueError:
            return {"ok": False, "message_nl": "Onbekende actie."}
        if updated is None:
            return {"ok": False, "message_nl": "Melding niet gevonden of behoort toe aan iemand anders."}
        dismiss_wall_proactive_alert(self._settings_dir, notification_id)
        bandit = self.router.store.evaluate_bandit(principal_id=principal_id, topic_key=updated.topic_key, now=now or self._clock())
        return {
            "ok": True, "notification_id": updated.notification_id, "outcome": updated.outcome,
            "topic_key": updated.topic_key, "consecutive_ignores": bandit.consecutive_ignores,
            "tier_penalty": bandit.tier_penalty,
            "backoff_until": None if bandit.backoff_until is None else bandit.backoff_until.isoformat(),
            "message_nl": _ACK_MESSAGES_NL.get(clean_action, "Opgeslagen."),
        }

    def make_telegram_callback_handler(self) -> Callable[[str, Any], str]:
        def _handle(principal_id: str, message: Any) -> str:
            parsed = parse_callback_data(getattr(message, "callback_data", None))
            if parsed is None:
                return "Onbekende knop."
            action, nid = parsed
            res = self.handle_feedback_action(nid, principal_id=principal_id, action=action)
            return str(res.get("message_nl") or "Opgeslagen.")
        return _handle


def build_calm_escalation_dispatcher(
    *, engine: sa.Engine, tenant_id: str, installation_id: str, settings_dir: Path,
    runtime_root: Path, proactive_delivery: Any = None, telegram_bindings_file: str | None = None,
    timezone_name: str = "Europe/Amsterdam",
) -> CalmEscalationDispatcher:
    store: ProactiveFeedbackStore = PostgresProactiveFeedbackStore(
        engine, scope=FeedbackScope(tenant_id=tenant_id, installation_id=installation_id)
    )
    router = CalmEscalationRouter(store, policy=default_attention_policy(timezone_name))

    dispatcher = CalmEscalationDispatcher(
        router, settings_dir=settings_dir, runtime_root=runtime_root,
        proactive_delivery=proactive_delivery, telegram_bindings_file=telegram_bindings_file,
        web_push_sender=None,
    )
    register_active_escalation_dispatcher(dispatcher)
    return dispatcher


def handle_wall_proactive_action_cross_process(
    *, runtime_root: Path, mp_dir: Path, notification_id: str, action: str
) -> dict[str, Any]:
    """Process a `/wand` 1-tap action chip cleanly when `:8765` runs out-of-process from Core.

    Never trusts client-supplied `principal_id`: requires `notification_id` to
    match an active wall card in `proactive-inbox.json` and derives the owner
    `principal_id` strictly server-side from that card. In guest mode, ONLY
    Tier 4 `safety_override` cards may be acknowledged/dismissed.
    """
    clean_nid = str(notification_id or "").strip()
    clean_action = str(action or "").strip().lower()
    if not clean_nid or clean_action not in _ACK_MESSAGES_NL:
        return {"ok": False, "message_nl": "Ongeldige melding of actie."}

    matched_card = next(
        (
            item
            for item in read_wall_proactive_alerts(mp_dir, since_ms=0, include_internal=True)
            if str(item.get("notification_id") or item.get("id") or "") == clean_nid
        ),
        None,
    )
    if matched_card is None:
        return {"ok": False, "message_nl": "Melding niet gevonden op wandscherm."}

    is_safety = matched_card.get("tier") == 4 or matched_card.get("kind") == "safety_override"
    if is_guest_mode_active(mp_dir, runtime_root) and not is_safety:
        return {"ok": False, "message_nl": "Acties zijn uitgeschakeld in gastmodus."}

    resolved_pid = str(matched_card.get("principal_id") or "").strip()
    active = get_active_escalation_dispatcher()
    if active is not None and resolved_pid:
        return active.handle_feedback_action(clean_nid, principal_id=resolved_pid, action=clean_action)

    persisted = False
    db_attempted = False
    if resolved_pid:
        try:
            env_map = _load_runtime_env(runtime_root)
            dsn = env_map.get("EVA_DATABASE_DSN", "")
            if not dsn and env_map.get("EVA_DATABASE_DSN_FILE"):
                dsn_file = Path(env_map["EVA_DATABASE_DSN_FILE"])
                if dsn_file.is_file():
                    dsn = dsn_file.read_text(encoding="utf-8").strip()
            t_id = env_map.get("EVA_RUNTIME_TENANT_ID") or env_map.get("EVA_BACKGROUND_TENANT_ID", "")
            i_id = env_map.get("EVA_RUNTIME_INSTALLATION_ID") or env_map.get("EVA_BACKGROUND_INSTALLATION_ID", "")
            if dsn and t_id and i_id:
                db_attempted = True
                from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn

                eng = sa.create_engine(sqlalchemy_postgres_dsn(dsn))
                try:
                    store = PostgresProactiveFeedbackStore(eng, scope=FeedbackScope(tenant_id=t_id, installation_id=i_id))
                    persisted = store.record_action(clean_nid, principal_id=resolved_pid, action=clean_action) is not None
                finally:
                    eng.dispose()
        except Exception as exc:
            LOGGER.warning("Cross-process wall proactive action DB update failed: %s", exc)
    if db_attempted and not persisted:
        return {"ok": False, "message_nl": "Actie niet bevestigd in feedback-opslag."}

    dismiss_wall_proactive_alert(mp_dir, clean_nid)
    return {"ok": True, "notification_id": clean_nid, "action": clean_action, "persisted": persisted, "message_nl": _ACK_MESSAGES_NL[clean_action]}


def _load_runtime_env(runtime_root: Path) -> dict[str, str]:
    result = dict(os.environ)
    env_file = runtime_root / "runtime.env"
    if not env_file.is_file() or env_file.is_symlink():
        return result
    try:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            result.setdefault(k.strip(), v)
    except OSError:
        pass
    return result


__all__ = [
    "CalmEscalationDispatcher", "build_calm_escalation_dispatcher", "get_active_escalation_dispatcher",
    "handle_wall_proactive_action_cross_process", "is_guest_mode_active",
    "register_active_escalation_dispatcher", "resolve_active_member_telegram_chat_id",
]
