"""End-to-end tests for PersonDirectory, 1-click Telegram invites, and role isolation (#190)."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from uuid import UUID

import pytest

from eva.adapters.credentials.telegram_bindings import load_principal_bindings
from eva.application.conversation import ConversationTurn
from eva.application.household_head_settings import (
    DEFAULT_EVA_PROFILE,
    DEFAULT_LOLA_TELEGRAM_ID,
    DEFAULT_OWNER_TELEGRAM_ID,
    HouseholdHeadSettings,
    normalize_person_role,
)
from eva.application.telegram_ingress import (
    TelegramCoreReply,
    TelegramInboundMessage,
    TelegramIngressJob,
    TelegramIngressWorker,
    TelegramPrincipalBinding,
    TelegramPrincipalBindings,
)
from eva.bootstrap.optional_model_providers import OptionalConversationModel, OptionalModelProviders
from eva.bootstrap.person_directory_bridge import PersonDirectoryTelegramBridge
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.hermes_working_memory import (
    HermesWorkingMemoryStore,
    render_prompt_prefix_working_memory,
    resolve_principal_person_key,
)
from eva.providers.telegram_contacts import TelegramContactAuthority


class _FakeTelegramProvider:
    def __init__(self, updates: list[TelegramInboundMessage], *, bot_username: str = "eva_huis_bot") -> None:
        self._updates = list(updates)
        self.sent: list[tuple[str, str]] = []
        self.deleted_messages: list[tuple[str, int]] = []
        self.bot_username = bot_username

    def _call(self, method: str, payload: dict[str, Any], *, maximum_response_bytes: int = 4096) -> Any:
        _ = maximum_response_bytes
        if method == "getMe":
            return {"id": 999, "is_bot": True, "username": self.bot_username}
        if method == "deleteMessage":
            self.deleted_messages.append((str(payload["chat_id"]), int(payload["message_id"])))
            return True
        raise AssertionError(f"unexpected Telegram call: {method}")

    def poll(self, *, offset: int) -> tuple[TelegramInboundMessage, ...]:
        batch = tuple(u for u in self._updates if u.update_id >= offset)
        self._updates = [u for u in self._updates if u.update_id < offset]
        return batch

    def send_reply(self, message: TelegramInboundMessage, text: str) -> str:
        self.sent.append((message.chat_id, text))
        return f"msg-{len(self.sent)}"


class _FakeIngressStore:
    def __init__(self) -> None:
        self.offset = 1
        self.admitted_texts: list[tuple[str, str | None]] = []
        self.prepared_replies: list[str] = []
        self.rejected: list[tuple[int, str]] = []

    def next_offset(self) -> int:
        return self.offset

    def reject(self, message: TelegramInboundMessage, *, reason: str) -> str:
        self.offset = max(self.offset, message.update_id + 1)
        self.rejected.append((message.update_id, reason))
        return reason

    def admit(
        self, message: TelegramInboundMessage, *, principal_id: str, private_grant: str | None = None,
    ) -> TelegramIngressJob | None:
        self.offset = max(self.offset, message.update_id + 1)
        self.admitted_texts.append((principal_id, message.text))
        return TelegramIngressJob(message=message, principal_id=principal_id, phase="admitted", revision=1)

    def reject_admitted(self, job: TelegramIngressJob, *, reason: str, now: datetime) -> str:
        _ = now
        self.rejected.append((job.message.update_id, reason))
        return reason

    def prepare_reply(self, job: TelegramIngressJob, reply: TelegramCoreReply, *, now: datetime) -> TelegramIngressJob:
        _ = now
        self.prepared_replies.append(reply.text)
        return TelegramIngressJob(
            message=job.message,
            principal_id=job.principal_id,
            phase="prepared",
            revision=job.revision + 1,
            reply=reply,
        )

    def fail_processing(self, job: TelegramIngressJob, error: Exception, *, now: datetime) -> None:
        raise error

    def claim_delivery(self, job: TelegramIngressJob, *, now: datetime) -> TelegramIngressJob | None:
        _ = now
        return job

    def acknowledge_delivery(self, job: TelegramIngressJob, provider_message_id: str, *, now: datetime) -> None:
        _ = (job, provider_message_id, now)

    def mark_delivery_ambiguous(self, job: TelegramIngressJob, error: Exception, *, now: datetime) -> None:
        raise error


class _FakeCore:
    def __init__(self) -> None:
        self.turns: list[tuple[str, str, str]] = []

    def stop_pending(self, message: Any, *, stop_message: Any, principal_id: str, audience: Any) -> None:
        pass

    def respond(self, message: TelegramInboundMessage, *, principal_id: str, audience: Any) -> TelegramCoreReply:
        _ = audience
        self.turns.append((principal_id, message.chat_id, message.text or ""))
        txt = f"Core antwoord aan {principal_id}"
        return TelegramCoreReply(
            f"telegram:{message.chat_id}",
            f"telegram:{message.chat_id}:{message.message_id}",
            txt,
            hashlib.sha256(txt.encode("utf-8")).hexdigest(),
        )


def test_zero_hardcoded_pii_and_persisted_owner_resolution(tmp_path: Path) -> None:
    assert DEFAULT_OWNER_TELEGRAM_ID == 1000000001
    assert DEFAULT_LOLA_TELEGRAM_ID == 1000000002
    assert not hasattr(HouseholdHeadSettings, "nonexistent")
    blob = json.dumps(DEFAULT_EVA_PROFILE, ensure_ascii=False).lower()
    assert "jaap" not in blob
    assert "lola" not in blob

    persisted_owner_tg = 4242424242
    (tmp_path / "household-head-state.json").write_text(
        json.dumps(
            {
                "contract": "EvaHouseholdHeadState/v1",
                "revision": 2,
                "updated_at": "2026-12-07T02:00:00Z",
                "telegram_bot_username": "",
                "eva_profile": dict(DEFAULT_EVA_PROFILE),
                "previous_eva_profile": None,
                "members": [
                    {
                        "member_id": "owner-custom",
                        "display_name": "Eigenaar",
                        "role": "gezinshoofd",
                        "telegram_user_id": persisted_owner_tg,
                        "status": "active",
                        "notes": "Eigenaar",
                    }
                ],
                "invites": [],
            }
        ),
        encoding="utf-8",
    )
    hh = HouseholdHeadSettings(tmp_path)
    assert hh.owner_telegram_id == persisted_owner_tg
    st = hh.status()
    assert len(st["members"]) == 1
    UUID(st["members"][0]["principal_id"])
    UUID(st["members"][0]["principal_binding_id"])


def test_one_click_invite_redemption_home_location_and_revocation(tmp_path: Path) -> None:
    if not hasattr(HouseholdHeadSettings, "_locked"):
        pytest.skip("requires POSIX fcntl")
    now = datetime(2026, 12, 7, 3, 0, 0, tzinfo=UTC)
    owner_tg = 111111111
    mama_tg = 222222222
    stranger_tg = 333333333
    owner_pid = "11111111-1111-4111-8111-111111111111"
    owner_bid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

    hh = HouseholdHeadSettings(tmp_path, owner_telegram_id=owner_tg)
    bindings_path = tmp_path / "telegram-principal-bindings.json"
    bindings_path.write_text(
        json.dumps(
            {
                "contract": "EvaTelegramPrincipalBindings/v2",
                "bindings": [
                    {
                        "telegram_user_id": owner_tg,
                        "principal_id": owner_pid,
                        "principal_binding_id": owner_bid,
                        "allowed_chat_ids": [str(owner_tg)],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    bindings_path.chmod(0o600)
    provider = _FakeTelegramProvider([], bot_username="onze_eva_bot")
    bridge = PersonDirectoryTelegramBridge(
        engine=None,
        provider=provider,
        bindings_file=bindings_path,
        mp_dir=tmp_path,
        owner_principal_id=owner_pid,
        owner_binding_id=owner_bid,
    )
    initial_bindings = bridge.bootstrap(now=now)
    assert initial_bindings is not None
    assert hh.status(now=now)["telegram_bot_username"] == "onze_eva_bot"

    store = _FakeIngressStore()
    core = _FakeCore()
    worker = TelegramIngressWorker(
        provider=provider,
        core=core,
        store=store,
        bindings=initial_bindings,
        person_directory=bridge,
    )

    # 1. Owner creates a remote-family invite via /uitnodigen Mama familie_extern
    provider._updates.append(
        TelegramInboundMessage(
            update_id=1,
            chat_id=str(owner_tg),
            message_id=10,
            sender_id=owner_tg,
            occurred_at=now,
            text="/uitnodigen Mama familie_extern",
        )
    )
    assert worker.run_once() == "processed"
    invite_reply = provider.sent[-1][1]
    m_link = re.search(r"https://t\.me/onze_eva_bot\?start=(inv_[A-Za-z0-9_-]+)", invite_reply)
    assert m_link is not None
    raw_token = m_link.group(1)
    # Outgoing raw token MUST be redacted in TelegramIngressStore.prepare_reply!
    assert raw_token not in store.prepared_replies[-1]
    assert "inv_[REDACTED]" in store.prepared_replies[-1]

    # 1b. Owner accidentally clicking their own invite link MUST NOT burn the single-use token
    assert hh.redeem_telegram_invite(raw_token=raw_token, telegram_user_id=owner_tg, now=now) is None

    # 2. Mama clicks Start -> /start inv_<token>
    provider._updates.append(
        TelegramInboundMessage(
            update_id=2,
            chat_id=str(mama_tg),
            message_id=11,
            sender_id=mama_tg,
            occurred_at=now,
            text=f"/start {raw_token}",
        )
    )
    assert worker.run_once() == "processed"
    assert store.admitted_texts[-1][1] == "/start [uitnodiging-ingewisseld]"
    mama_pid = store.admitted_texts[-1][0]
    UUID(mama_pid)
    assert "Hoi Mama!" in provider.sent[-1][1]
    assert "/woonplaats" in provider.sent[-1][1]

    reloaded = load_principal_bindings(str(bindings_path))
    assert reloaded.resolve(mama_tg, str(mama_tg)) == mama_pid

    # 3. Replaying the burned single-use token by a stranger is rejected
    provider._updates.append(
        TelegramInboundMessage(
            update_id=3,
            chat_id=str(stranger_tg),
            message_id=12,
            sender_id=stranger_tg,
            occurred_at=now,
            text=f"/start {raw_token}",
        )
    )
    assert worker.run_once() == "processed"
    assert store.rejected[-1] == (3, "sender_or_chat_not_authorized")

    # 4. Mama sets her own woonplaats via /woonplaats Groningen, then chats normally
    provider._updates.extend(
        [
            TelegramInboundMessage(
                update_id=4,
                chat_id=str(mama_tg),
                message_id=13,
                sender_id=mama_tg,
                occurred_at=now,
                text="/woonplaats Groningen",
            ),
            TelegramInboundMessage(
                update_id=5,
                chat_id=str(mama_tg),
                message_id=14,
                sender_id=mama_tg,
                occurred_at=now,
                text="Wat voor weer wordt het vandaag?",
            ),
        ]
    )
    assert worker.run_once() == "processed"
    assert "Groningen" in provider.sent[-2][1]
    assert core.turns[-1] == (mama_pid, str(mama_tg), "Wat voor weer wordt het vandaag?")

    ctx = hh.build_turn_context(principal_id=mama_pid, conversation_id=f"telegram:{mama_tg}", now=now)
    assert ctx["allowed"] is True
    assert ctx["speaker_role"] == "familie_extern"
    assert ctx["home_location"] == "Groningen"
    assert "Woonplaats van Mama: Groningen" in ctx["self_context_note"]
    assert "Bedien NOOIT lampen" in ctx["self_context_note"]

    # 5. Owner revokes Mama -> bindings file drops Mama immediately
    provider._updates.append(
        TelegramInboundMessage(
            update_id=6,
            chat_id=str(owner_tg),
            message_id=15,
            sender_id=owner_tg,
            occurred_at=now,
            text="/intrekken Mama",
        )
    )
    assert worker.run_once() == "processed"
    reloaded_after = load_principal_bindings(str(bindings_path))
    assert reloaded_after.resolve(mama_tg, str(mama_tg)) is None


def test_role_tool_filtering_hermes_isolation_and_ha_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    hh = HouseholdHeadSettings(tmp_path, owner_telegram_id=111111111)
    hh.update_member_or_invite(
        action="upsert_member",
        role="familie_extern",
        display_name="Mama",
        telegram_user_id=222222222,
        home_location="Zwolle",
    )
    hh.update_member_or_invite(
        action="upsert_member",
        role="bekende",
        display_name="Buurman",
        telegram_user_id=333333333,
    )
    hh.update_member_or_invite(
        action="upsert_member",
        role="gezin",
        display_name="Dochter",
        telegram_user_id=444444444,
    )
    members = {m["display_name"]: m for m in hh.status()["members"]}
    mama_pid = members["Mama"]["principal_id"]
    buur_pid = members["Buurman"]["principal_id"]
    dochter_pid = members["Dochter"]["principal_id"]
    owner_m = next(m for m in hh.status()["members"] if m["role"] == "gezinshoofd")
    owner_pid = owner_m["principal_id"]

    store = HermesWorkingMemoryStore(tmp_path)
    store.update_environment_card(entry_text="Geheime LAN router 10.0.0.1")
    store.update_person_card(person_key=f"person:{mama_pid}", entry_text="Houdt van thee")
    assert resolve_principal_person_key(owner_pid, tmp_path) == "owner"
    assert resolve_principal_person_key(mama_pid, tmp_path) == f"person:{mama_pid}"
    assert resolve_principal_person_key(buur_pid, tmp_path) is None

    mama_prefix = render_prompt_prefix_working_memory(
        mp_dir=tmp_path, principal_id=mama_pid, audience_kind="private_person"
    )
    assert "Houdt van thee" in mama_prefix
    assert "10.0.0.1" not in mama_prefix

    class _StubBaseline:
        def credential_status(self) -> Any:
            return type("S", (), {"ready": True, "state": "ready"})()

    opt = OptionalConversationModel(_StubBaseline(), OptionalModelProviders(_StubBaseline(), tmp_path))
    all_tools = (
        "memory_search",
        "search_personal_memory",
        "search_public_info",
        "list_telegram_contacts",
        "send_telegram_message",
        "beheer_werkgeheugen_en_skills",
        "home_assistant_call_service",
        "send_camera_photo",
        "beheer_wandscherm",
        "voer_systeem_en_engineering_uit",
    )
    mama_turn = ConversationTurn.private(
        "t1", "i1", mama_pid, "telegram:222222222", "m1", "Zet het licht aan", "2026-12-07T03:00:00Z"
    )
    _, mama_kw = opt._prepare_household_and_pulse(mama_turn, (), {"available_actions": all_tools})
    assert set(mama_kw["available_actions"]) == {
        "memory_search",
        "search_personal_memory",
        "search_public_info",
        "list_telegram_contacts",
        "send_telegram_message",
    }

    buur_turn = ConversationTurn.private(
        "t1", "i1", buur_pid, "telegram:333333333", "m2", "Hallo", "2026-12-07T03:00:00Z"
    )
    _, buur_kw = opt._prepare_household_and_pulse(buur_turn, (), {"available_actions": all_tools})
    assert set(buur_kw["available_actions"]) == {"memory_search", "search_personal_memory"}

    # Server-side SmartHomeFastActions & CameraPhotoConversationActions isolation
    from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
    from eva.providers.home_assistant import HomeAssistantProviderSettings
    from eva.providers.smart_home_fast_actions import SmartHomeFastActions

    ha_cfg = HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123",
        credential="tok",
        effects_enabled=True,
        effect_allowlist=("light.woonkamer:turn_on",),
        effect_principal_sha256_allowlist=(
            hashlib.sha256(owner_pid.encode()).hexdigest(),
            hashlib.sha256(dochter_pid.encode()).hexdigest(),
        ),
        event_domains=("light",),
        api_enabled=True,
    )
    sh_fast = SmartHomeFastActions(ha_cfg)
    dochter_turn = ConversationTurn.private(
        "t1", "i1", dochter_pid, "telegram:444444444", "m3", "Is er iemand thuis?", "2026-12-07T03:00:00Z"
    )
    assert sh_fast.available_for(dochter_turn) is True
    assert sh_fast.available_for(mama_turn) is False
    assert sh_fast.available_for(buur_turn) is False

    # Verify HomeAssistantProviderFactory external_tools preserve historical_receipt(None, None, ...) == None
    import sqlalchemy as sa
    from eva.providers.home_assistant import HomeAssistantProviderFactory

    ha_bundle = HomeAssistantProviderFactory.build(ha_cfg, sa.create_engine("sqlite://"))
    for ext_route in ha_bundle.external_tools:
        route_any: Any = ext_route
        if hasattr(route_any, "historical_receipt"):
            assert route_any.historical_receipt(None, None, "unused", {}) is None
        if set(route_any.action_names) & {"read_home_assistant_state", "set_home_assistant_light"}:
            assert route_any.available_for(mama_turn) is False

    # Camera active_context MUST NOT leak owner-person-card.json to secondary gezin members
    (tmp_path / "owner-person-card.json").write_text(
        json.dumps({"facts": ["PRIVÉ_OWNER_GEHEIM_CONTRACT_99"], "style_mirror": "kort"}),
        encoding="utf-8",
    )
    fake_rt = type("R", (), {"_dashboard_owner_principal_id": owner_pid, "_delegated_work_owner_service": None})()
    cam_actions = CameraPhotoConversationActions(lambda: fake_rt)
    assert cam_actions.available_for(dochter_turn) is True
    assert cam_actions.available_for(mama_turn) is False
    dochter_cam_ctx = "\n".join(cam_actions.active_context(dochter_turn))
    assert "PRIVÉ_OWNER_GEHEIM_CONTRACT_99" not in dochter_cam_ctx

    bindings = TelegramPrincipalBindings(
        (
            TelegramPrincipalBinding(111111111, owner_pid, ("111111111",), owner_m["principal_binding_id"]),
            TelegramPrincipalBinding(222222222, mama_pid, ("222222222",), members["Mama"]["principal_binding_id"]),
            TelegramPrincipalBinding(333333333, buur_pid, ("333333333",), members["Buurman"]["principal_binding_id"]),
            TelegramPrincipalBinding(444444444, dochter_pid, ("444444444",), members["Dochter"]["principal_binding_id"]),
        )
    )
    auth = TelegramContactAuthority(
        lambda t: owner_pid if t.principal_id == owner_pid else None,
        tenant_id="t1",
        installation_id="i1",
        owner_id=owner_pid,
        bindings_loader=lambda: bindings,
    )
    assert auth.resolve_caller(mama_turn) == (mama_pid, "Mama")
    with pytest.raises(Exception):
        auth.resolve_caller(buur_turn)

    app_ws = tmp_path / "appliance"
    rt_root = tmp_path / "runtime"
    (rt_root / "work" / "model-providers").mkdir(parents=True, exist_ok=True)
    (rt_root / "work" / "model-providers" / "household-head-state.json").write_text(
        (tmp_path / "household-head-state.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    svc = ApplianceSetupService(
        workspace=app_ws,
        runtime_root=rt_root,
        repo_root=Path(__file__).resolve().parents[3],
        dry_run_apply=True,
    )
    svc.save_module(
        "smart_home",
        {"enabled": True, "url": "http://127.0.0.1:8123", "token": "tok_test_1234567890", "allow_effects": True},
    )
    svc._save_telegram_contacts_and_bindings(
        [
            {"telegram_user_id": 111111111, "name": "Gezinshoofd", "role": "owner", "principal_id": owner_pid, "principal_binding_id": owner_m["principal_binding_id"]},
            {"telegram_user_id": 444444444, "name": "Dochter", "role": "gezin", "principal_id": dochter_pid, "principal_binding_id": members["Dochter"]["principal_binding_id"]},
            {"telegram_user_id": 222222222, "name": "Mama", "role": "familie_extern", "principal_id": mama_pid, "principal_binding_id": members["Mama"]["principal_binding_id"]},
        ],
        svc._load_state()["ids"],
    )
    svc.apply_installation()
    env_text = (rt_root / "runtime.env").read_text(encoding="utf-8")
    mama_sha = hashlib.sha256(mama_pid.encode("utf-8")).hexdigest()
    dochter_sha = hashlib.sha256(dochter_pid.encode("utf-8")).hexdigest()
    assert dochter_sha in env_text
    assert mama_sha not in env_text

    (rt_root / "work" / "model-providers" / "biometric-voiceprints.json").write_text(
        json.dumps({"profiles": {"owner-primary": {"dsp64": [0.1] * 64}}}),
        encoding="utf-8",
    )
    assert svc._resolve_living_turn_audience(None, guest_mode_active=False, shared_wall=True) == ("guest", None)
    assert svc._resolve_living_turn_audience(
        {"status": "household_voice_candidate", "member_id": members["Dochter"]["member_id"], "display_name": "Dochter"},
        guest_mode_active=False,
        shared_wall=True,
    ) == ("household_member", dochter_pid)
    assert normalize_person_role("ouder") == "familie_extern"


@pytest.mark.parametrize("case", ["missing", "ambiguous", "group", "wrong_grant", "bool", "normal", "legacy"])
def test_missing_directory_requires_unique_private_owner_binding(tmp_path, monkeypatch, case):
    owner = "11111111-1111-4111-8111-111111111111"
    grant = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    member = "22222222-2222-4222-8222-222222222222"
    other = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    monkeypatch.setenv("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "333")
    rows = [dict(telegram_user_id=333, principal_id=member, principal_binding_id=other, allowed_chat_ids=["333"])]
    if case != "missing":
        rows.append(dict(telegram_user_id=True if case == "bool" else 222, principal_id=owner,
                         principal_binding_id=other if case == "wrong_grant" else grant,
                         allowed_chat_ids=[{"group": "-444", "bool": "1"}.get(case, "222")]))
    if case == "ambiguous":
        rows.append(dict(rows[-1], telegram_user_id=111, allowed_chat_ids=["111"]))
    if case == "legacy":
        for row in rows:
            row.pop("principal_binding_id")
    path = tmp_path / "bindings.json"
    contract = "EvaTelegramPrincipalBindings/v1" if case == "legacy" else "EvaTelegramPrincipalBindings/v2"
    original = json.dumps({"contract": contract, "bindings": rows})
    path.write_text(original, encoding="utf-8")
    path.chmod(0o600)
    bridge = PersonDirectoryTelegramBridge(engine=None, provider=object(), mp_dir=tmp_path,
        bindings_file=path, owner_principal_id=owner, owner_binding_id=grant)
    if case in {"normal", "legacy"}:
        hh = bridge._hh()
        assert hh is not None and hh.owner_telegram_id == 222
    else:
        assert bridge.bootstrap() is None
        assert not (tmp_path / "household-head-state.json").exists()
        assert path.read_text(encoding="utf-8") == original


def test_reassigned_telegram_address_cannot_carry_over_an_old_group_grant():
    from eva.application.task_runtime import engine
    prior = dict(telegram_user_id=222, principal_id="first", principal_binding_id="bound",
                 allowed_chat_ids=["222", "-1001"])
    member = dict(prior, status="active", role="gezin")
    for changed in ({"principal_id": "other"}, {"principal_binding_id": "new"}):
        row, = engine().directory_bindings([dict(member, **changed)], [prior], "", "")
        assert row["allowed_chat_ids"] == ["222"]
    row, = engine().directory_bindings([member], [prior], "", "")
    assert row["allowed_chat_ids"] == ["-1001", "222"]


def test_retract_pending_invitation_releases_the_lock_before_reading_status(tmp_path, monkeypatch):
    from contextlib import contextmanager
    hh = HouseholdHeadSettings(tmp_path, owner_telegram_id=101)
    invite = hh.create_invite(label="Pending", role="gast")
    locked = hh._locked
    inside = False

    @contextmanager
    def guard():
        nonlocal inside
        assert not inside, "nested file lock while reading household status"
        with locked():
            inside = True
            try:
                yield
            finally:
                inside = False

    monkeypatch.setattr(hh, "_locked", guard)
    response = hh.handle_owner_telegram_command(telegram_user_id=101, chat_id="101", text="/intrekken Pending")
    assert response and "ingetrokken" in response
    assert hh.status()["invites"][0]["status"] == "revoked"
    assert hh.redeem_telegram_invite(raw_token=invite["start_command"].split()[1], telegram_user_id=303) is None


def test_guest_identity_cannot_inherit_the_dashboard_owner_or_access_house_rules(tmp_path):
    hh = HouseholdHeadSettings(tmp_path, owner_telegram_id=101)
    hh.update_eva_profile(household_rules=["Private house rule"])
    guest = hh.build_turn_context(principal_id="guest-room-visitor", conversation_id="dashboard:session")
    assert guest["speaker_role"] == "gast"
    assert "Private house rule" not in guest["self_context_note"]
    assert hh.handle_owner_telegram_command(telegram_user_id=True, chat_id="101", text="/gezin") is None


def test_invitation_prefers_existing_telegram_binding_over_same_name(tmp_path):
    hh = HouseholdHeadSettings(tmp_path, owner_telegram_id=101)
    hh.update_member_or_invite(action="upsert_member", display_name="Sam", role="gezin")
    state = hh.update_member_or_invite(action="upsert_member", display_name="Naam", role="gast", telegram_user_id=303)
    original = next(row for row in state["members"] if row.get("telegram_user_id") == 303)
    invite = hh.create_invite(label="Sam", role="gezin")
    redeemed = hh.redeem_telegram_invite(raw_token=invite["start_command"].split()[1], telegram_user_id=303)
    assert redeemed and redeemed["member"]["principal_id"] == original["principal_id"]
    assert sum(row.get("telegram_user_id") == 303 for row in hh.status()["members"]) == 1
