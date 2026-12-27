"""Compose and run Eva's aiogram v3 Telegram polling ingress (embedded or standalone)."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import re
import signal
from threading import Event, Thread
import traceback
from typing import Any, Callable
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.connectors.telegram import (
    LivingCoreTurnHttpAdapter,
    TelegramBotApiAdapter,
    TelegramPollingSession,
)
from eva.adapters.credentials.runtime_files import (
    read_runtime_secret_file,
    required_environment as _required_environment,
)
from eva.adapters.credentials.telegram_bindings import load_principal_bindings
from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.postgres.operational_timeline import external_timeline_scope
from eva.adapters.postgres.telegram_group_consent import (
    PostgresTelegramGroupConsentStore,
)
from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.adapters.postgres.telegram_pairing import PostgresTelegramPairingStore
from eva.application.conversation import (
    ConversationModelUsage, ConversationTurn,
    stream_conversation_text,
)
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_group_consent import TelegramGroupConsentResponder
from eva.application.telegram_ingress import (
    TELEGRAM_MAXIMUM_TEXT_CHARACTERS,
    PocketDecision,
    TelegramCoreReply,
    TelegramInboundMessage,
    TelegramIngressWorker,
    TelegramPrincipalBindings,
)
from eva.application.telegram_pairing import TelegramPairingResponder
from eva.bootstrap.delegated_work_commands import DelegatedWorkConversationCommands
from eva.bootstrap.person_directory_bridge import PersonDirectoryTelegramBridge
from eva.bootstrap.pocket_device_approval import PocketDeviceApproval
from eva.bootstrap.telegram_local_context import LocalTelegramContext, PhotoOffer, recent_local


def _fit_text(text: str) -> str:
    canonical = text.strip()
    if len(canonical) <= TELEGRAM_MAXIMUM_TEXT_CHARACTERS:
        return canonical
    return canonical[: TELEGRAM_MAXIMUM_TEXT_CHARACTERS - 1] + "…"


class InProcessLivingCoreTurnAdapter:
    """Zero-hop in-process Core turn adapter for embedded Telegram ingress."""

    def __init__(
        self,
        runtime: Any,
        *,
        tenant_id: str,
        installation_id: str,
        photo_sender: Any | None = None,
    ) -> None:
        self._runtime = runtime
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._photo_sender = photo_sender
        self._local_context = LocalTelegramContext()

    def observe_private_delivery(self, principal_id: str, chat_id: str, elapsed_ms: float | None = None,
                                 usage: ConversationModelUsage | None = None) -> None:
        """A delivered reply proves one turn, never a particular model call."""
        from eva.application.household_head_settings import HouseholdHeadSettings

        ledger = getattr(self._runtime, "_household_observation", None)
        if ledger is None or not chat_id.isdigit():
            return
        context = HouseholdHeadSettings().build_turn_context(
            principal_id=principal_id, conversation_id=f"telegram:{chat_id}")
        if (context.get("allowed") is not True or context.get("person_principal_id") != principal_id
                or context.get("speaker_role") not in {"gezinshoofd", "gezin"}):
            return
        owner = str(getattr(self._runtime, "_dashboard_owner_principal_id", ""))
        # A display name is not a stable identity. Attribute other verified
        # family turns to the household without guessing an individual.
        member = "owner" if principal_id == owner else "household-shared"
        ledger.record_turn(principal_id=member, channel="telegram", used_model=None,
                           elapsed_ms=elapsed_ms, model_usage=usage)

    def _build_turn(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
    ) -> ConversationTurn:
        if audience.principal_id != principal_id:
            raise ValueError("Telegram turn audience principal differs")
        if message.chat_id.startswith("-") != (audience.kind == "telegram_group"):
            raise ValueError("Telegram turn audience differs from chat")
        if audience.kind == "telegram_group" and audience.group_chat_id != message.chat_id:
            raise ValueError("Telegram group audience differs from chat")
        conversation_id = f"telegram:{message.chat_id}"
        message_id = f"telegram:{message.chat_id}:{message.message_id}"
        return ConversationTurn(
            tenant_id=self._tenant_id,
            installation_id=self._installation_id,
            principal_id=principal_id,
            conversation_id=conversation_id,
            message_id=message_id,
            text=message.text or "",
            occurred_at=message.occurred_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            audience=audience,
            reply_context=message.reply_context,
        )

    def _local_report(self, turn: ConversationTurn, last=None) -> TelegramCoreReply | None:
        from eva.bootstrap.school_day import private_report
        from eva.bootstrap.camera_correction import correction
        report = private_report(self._runtime, turn)
        topic = "Ik gaf een privéoverzicht over school. De gegevens zijn hier afgeschermd."
        offers = []
        if report is None:
            topic = "Ik reageerde op een naam of correctie bij een camerafoto."
            pending = last.offer if last is not None else None
            answer = " ".join(turn.text.casefold().split()).strip(" .!,")
            if pending and answer in {"nee", "nee bedankt", "liever niet"}:
                report = "Prima, ik laat het bij de naam op die foto."
            else:
                approved = pending if answer in {"ja", "ja graag", "ja doe maar", "ja, doe maar"} else None
                report = correction(self._runtime, turn, confirmation=approved,
                                    offer=lambda *args: offers.append(PhotoOffer(*args)))
            if offers:
                topic = "Ik vroeg of ik iemand op een camerafoto lokaal als bekende mag leren herkennen."
        if report is not None:
            fitted = _fit_text(report)
            return TelegramCoreReply(turn.conversation_id, turn.message_id, fitted,
                                     hashlib.sha256(fitted.encode()).hexdigest(), ephemeral=True,
                                     on_delivered=self._local_context.after_delivery(
                                         turn, topic, offers[0] if offers else None))
        return None

    def _finish_reply(
        self,
        turn: ConversationTurn,
        reply: Any,
        *,
        run_after: bool,
        message: TelegramInboundMessage | None = None,
    ) -> TelegramCoreReply:
        if self._photo_sender is not None and message is not None and not message.chat_id.startswith("-"):
            try:
                import base64
                from eva.application.outbound_media_claims import claim_telegram_outbound_photo

                claimed = claim_telegram_outbound_photo(turn.message_id)
                if claimed is not None and claimed.get("image_base64"):
                    raw_img = base64.b64decode(str(claimed["image_base64"]))
                    from eva.operations.camera_photo_receipts import outbound_callback
                    callback = outbound_callback(message.chat_id, raw_img, getattr(self._photo_sender, "bot_id", None))
                    self._photo_sender.send_photo_bytes(message.chat_id, filename=str(claimed.get("filename") or "camera.jpg"),
                        raw_bytes=raw_img, reply_to_message_id=message.message_id,
                        **({"on_receipt": callback} if callback else {}))
            except Exception:
                pass
        if run_after:
            Thread(
                target=self._runtime.after_response,
                args=(turn, reply),
                daemon=True,
                name="eva-tg-after-response",
            ).start()
        fitted = _fit_text(reply.text)
        return TelegramCoreReply(
            turn.conversation_id,
            turn.message_id,
            fitted,
            hashlib.sha256(fitted.encode("utf-8")).hexdigest(),
            vault_request_id=_verified_card_id(self._runtime, turn), model_usage=getattr(reply, "model_usage", None),
        )

    def _core_reply(self, turn: ConversationTurn, message: TelegramInboundMessage, last: Any) -> TelegramCoreReply:
        from eva.adapters.model.contracts import ConversationModelRateLimited

        try:
            reply = self._runtime.respond(turn, recent_local(last))
        except ConversationModelRateLimited:
            # The provider refused this attempt. A second turn could repeat an
            # earlier action. Deliver a notice through the normal recipient fence.
            text = ("Mijn antwoord is onderbroken doordat de modeldienst tijdelijk te veel "
                    "verzoeken krijgt. Ik kan de uitkomst van je opdracht nog niet bevestigen.")
            return TelegramCoreReply(turn.conversation_id, turn.message_id, text,
                                     hashlib.sha256(text.encode("utf-8")).hexdigest())
        return self._finish_reply(turn, reply, run_after=True, message=message)

    def respond(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
    ) -> TelegramCoreReply:
        turn = self._build_turn(message, principal_id=principal_id, audience=audience)
        self._runtime.admit_turn_audience(turn)
        last = self._local_context.take(turn)
        report = self._local_report(turn, last)
        if report is not None:
            return report
        if message.chat_id.isdigit() and int(message.chat_id) > 0:
            delegated = getattr(self._runtime, "respond_telegram_delegated_work", None)
            if callable(delegated):
                d_reply = delegated(
                    turn,
                    telegram_user_id=int(message.chat_id),
                    chat_id=message.chat_id,
                )
                if d_reply is not None:
                    return self._finish_reply(turn, d_reply, run_after=False)
        return self._core_reply(turn, message, last)

    def respond_stream(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
        on_delta: Callable[[str], None],
    ) -> TelegramCoreReply:
        turn = self._build_turn(message, principal_id=principal_id, audience=audience)
        self._runtime.admit_turn_audience(turn)
        last = self._local_context.take(turn)
        report = self._local_report(turn, last)
        if report is not None:
            return report
        if message.chat_id.isdigit() and int(message.chat_id) > 0:
            delegated = getattr(self._runtime, "respond_telegram_delegated_work", None)
            if callable(delegated):
                d_reply = delegated(
                    turn,
                    telegram_user_id=int(message.chat_id),
                    chat_id=message.chat_id,
                )
                if d_reply is not None:
                    return self._finish_reply(turn, d_reply, run_after=False)
        raw_visible = visible = ""

        def _emit(chunk: str) -> None:
            nonlocal raw_visible, visible
            if not chunk:
                return
            raw_visible += chunk
            unbounded = raw_visible.strip()
            tg_text = (
                unbounded[:-1]
                if len(unbounded) == TELEGRAM_MAXIMUM_TEXT_CHARACTERS
                else _fit_text(unbounded)
            )
            if tg_text.startswith(visible):
                safe = tg_text[len(visible) :]
                if safe:
                    on_delta(safe)
                    visible = tg_text

        with stream_conversation_text(_emit):
            final_reply = self._core_reply(turn, message, last)
        if raw_visible and final_reply.text.startswith(visible):
            tail = final_reply.text[len(visible) :]
            if tail:
                on_delta(tail)
        return final_reply

    def stop_pending(
        self,
        message: TelegramInboundMessage,
        *,
        stop_message: TelegramInboundMessage,
        principal_id: str,
        audience: MemoryAudience,
    ) -> None:
        if stop_message.chat_id != message.chat_id or stop_message.sender_id != message.sender_id:
            raise ValueError("stop sender differs")
        turn = self._build_turn(message, principal_id=principal_id, audience=audience)
        stop_turn = self._build_turn(stop_message, principal_id=principal_id, audience=audience)
        self._runtime.request_turn_stop(turn, request_message_id=stop_turn.message_id)


def _delegated_commands(
    engine: sa.Engine,
    *,
    tenant_id: str,
    installation_id: str,
    bindings: TelegramPrincipalBindings,
) -> DelegatedWorkConversationCommands | None:
    names = (
        "EVA_DELEGATED_WORK_OWNER_PRINCIPAL_ID",
        "EVA_DELEGATED_WORK_OWNER_BINDING_ID",
    )
    values = {name: os.environ.get(name, "").strip() for name in names}
    if not any(values.values()):
        return None
    if not all(values.values()):
        raise RuntimeError("delegated Telegram command authority is incomplete")
    try:
        scope = external_timeline_scope(
            tenant_id,
            installation_id,
            "delegated Telegram command scope is required",
        )
        owner = UUID(values["EVA_DELEGATED_WORK_OWNER_PRINCIPAL_ID"])
        binding = UUID(values["EVA_DELEGATED_WORK_OWNER_BINDING_ID"])
    except ValueError as error:
        raise RuntimeError("delegated Telegram command authority is invalid") from error
    if not bindings.contains_binding(
        principal_id=str(owner), principal_binding_id=binding
    ):
        raise RuntimeError(
            "delegated Telegram owner binding is absent from the trusted bindings"
        )
    return DelegatedWorkConversationCommands(
        PostgresDelegatedWorkStore(engine, scope),
        owner_principal_id=owner,
        principal_binding_id=binding,
    )


def _log_redacted_retry(error: BaseException) -> None:
    raw_detail = str(error) or ""
    if getattr(error, "__cause__", None) is not None:
        cause = error.__cause__
        raw_detail = f"{raw_detail} (cause={type(cause).__name__}: {cause})"
    safe_detail = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", raw_detail)
    safe_detail = re.sub(
        r"(Bearer\s+)[A-Za-z0-9._-]+", r"\1[REDACTED]", safe_detail, flags=re.I
    )
    safe_detail = re.sub(r"\s+", " ", safe_detail).strip()[:240]
    frames = traceback.extract_tb(error.__traceback__)
    loc = (
        f"{frames[-1].filename.rsplit('/', 1)[-1].rsplit(chr(92), 1)[-1]}:{frames[-1].lineno}"
        if frames
        else "unknown"
    )
    print(
        f"Telegram ingress retry after {type(error).__name__} ({loc}): {safe_detail or 'no detail'}",
        flush=True,
    )


def _pocket_confirmation_handler(
    approval: PocketDeviceApproval, *, tenant_id: str, installation_id: str,
) -> Callable[[TelegramInboundMessage, str], PocketDecision]:
    """Only embedded trusted polling supplies real provider sender and chat metadata."""

    def handle(message: TelegramInboundMessage, principal_id: str) -> PocketDecision:
        if message.text is None or message.chat_id != str(message.sender_id):
            return "invalid"
        turn = ConversationTurn.private(
            tenant_id=tenant_id,
            installation_id=installation_id,
            principal_id=principal_id,
            conversation_id=f"telegram:{message.chat_id}",
            message_id=f"telegram:{message.chat_id}:{message.message_id}",
            text=message.text,
            occurred_at=message.occurred_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        return approval.confirm_message(
            turn, telegram_user_id=message.sender_id, chat_id=message.chat_id,
        ) or "invalid"

    return handle


def _detect_lan_appliance_origin() -> str:
    explicit = os.environ.get("EVA_APPLIANCE_PUBLIC_ORIGIN", "").strip().rstrip("/")
    if explicit.startswith(("http://", "https://")):
        return explicit
    import socket

    host = "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            cand = s.getsockname()[0]
            if cand and not cand.startswith("127."):
                host = cand
    except OSError:
        pass
    https_port = os.environ.get("EVA_WIZARD_HTTPS_PORT", "8766").strip() or "8766"
    return f"https://{host}:{https_port}"


def _verified_card_id(runtime, turn) -> str | None:
    # A pending file is shared by the device. Only the exact authenticated
    # private turn that opened this card may receive the single-use link.
    if turn.audience.kind != "private_person":
        return None
    service = getattr(runtime, "_delegated_work_owner_service", None)
    source = getattr(service, "watch_source", None)
    if source is None:
        return None
    try:
        from eva.adapters.postgres.login_receipt import LoginReceipts

        if not source.public.services.with_name("pending-connection.json").is_file():
            return None
        _, _, result, _ = LoginReceipts(source).find(turn)
        return result["request"].get("request_id")
    except Exception:  # noqa: BLE001 - optional link, no identifiers or secrets in diagnostics
        return None


def _pending_vault_callbacks() -> tuple[Callable[[], str], Callable[[str, str], str | None]]:
    from eva.data_paths import appliance_state_candidates, runtime_data_dir
    from eva.operations.mcp_plugins.common import read_private_json
    from eva.operations.vault_fill_link import mint_pending_vault_fill_link

    def _read_marker() -> str:
        rt = runtime_data_dir()
        doc = read_private_json(rt / "work" / "model-providers" / "pending-connection.json", {})
        return f"{doc.get('service_id','')}:{doc.get('requested_at','')}" if isinstance(doc, dict) else ""

    def _mint_if_owner(principal_id: str, before_marker: str) -> str | None:
        rt = runtime_data_dir()
        owner_pid = (
            os.environ.get("EVA_DELEGATED_WORK_OWNER_PRINCIPAL_ID", "").strip()
            or os.environ.get("EVA_RUNTIME_PRINCIPAL_ID", "").strip()
        )
        if not owner_pid:
            for st_p in appliance_state_candidates(rt, include_legacy_workspace=False):
                if st_p.is_file():
                    try:
                        import json

                        owner_pid = str((json.loads(st_p.read_text(encoding="utf-8")).get("ids") or {}).get("principal_id") or "").strip()
                        break
                    except Exception:
                        pass
        if before_marker.startswith("bound:"):
            # This marker is constructed from a verified owner receipt in
            # memory. A Telegram principal may be a private bridge alias.
            return mint_pending_vault_fill_link(rt, base_origin=_detect_lan_appliance_origin(),
                                                expected_request_id=before_marker[6:])
        if not owner_pid or principal_id != owner_pid:
            return None
        current = read_private_json(rt / "work" / "model-providers" / "pending-connection.json", {})
        if current.get("request_id") and current.get("service_kind") != "ha_config_flow":
            return None
        after_marker = _read_marker()
        if not after_marker or after_marker == ":" or after_marker == before_marker:
            return None
        return mint_pending_vault_fill_link(rt, base_origin=_detect_lan_appliance_origin(),
                                           expected_request_id=current.get("request_id"))

    return _read_marker, _mint_if_owner


def _compose_worker(
    *,
    engine: sa.Engine,
    provider: TelegramBotApiAdapter,
    core: Any,
    bindings_reader: Callable[[], TelegramPrincipalBindings],
    pairing_secret: bytes,
    tenant_id: str,
    installation_id: str,
    pocket_approval: PocketDeviceApproval | None = None,
    person_directory: PersonDirectoryTelegramBridge | None = None,
) -> TelegramIngressWorker:
    bindings = bindings_reader()
    pairing_store = PostgresTelegramPairingStore(
        engine,
        tenant_id=tenant_id,
        installation_id=installation_id,
        trusted_bindings=bindings, bindings_reader=bindings_reader,
    )
    delegated_commands = _delegated_commands(
        engine,
        tenant_id=tenant_id,
        installation_id=installation_id,
        bindings=bindings,
    )
    return TelegramIngressWorker(
        provider,
        core,
        PostgresTelegramIngressStore(
            engine,
            tenant_id=tenant_id,
            installation_id=installation_id,
        ),
        bindings,
        TelegramPairingResponder(
            pairing_store,
            derivation_secret=pairing_secret,
        ),
        TelegramGroupConsentResponder(
            PostgresTelegramGroupConsentStore(
                engine, tenant_id=tenant_id, installation_id=installation_id
            )
        ),
        bindings_reader=bindings_reader,
        dynamic_bindings=pairing_store,
        delegated_work_commands=delegated_commands,
        tenant_id=tenant_id,
        installation_id=installation_id,
        reply_drafts=provider,
        streaming_core=core,
        on_private_delivery=None if isinstance(core, InProcessLivingCoreTurnAdapter) else getattr(core, "observe_private_delivery", None),
        on_private_measurement=core.observe_private_delivery if isinstance(core, InProcessLivingCoreTurnAdapter) else None,
        pocket_confirmation=(
            None if pocket_approval is None else _pocket_confirmation_handler(
                pocket_approval, tenant_id=tenant_id, installation_id=installation_id,
            )
        ),
        person_directory=person_directory,
        pending_vault_marker_reader=_pending_vault_callbacks()[0],
        pending_vault_link_provider=_pending_vault_callbacks()[1],
        callback_handler=_proactive_callback_handler(
            engine=engine, tenant_id=tenant_id, installation_id=installation_id
        ),
    )


def _proactive_callback_handler(
    *, engine: sa.Engine, tenant_id: str, installation_id: str
):
    from eva.adapters.postgres.proactive_feedback import (
        FeedbackScope,
        PostgresProactiveFeedbackStore,
    )
    from eva.application.calm_escalation import parse_callback_data
    from eva.bootstrap.calm_escalation_runtime import get_active_escalation_dispatcher

    def _handle(principal_id: str, message: Any) -> str:
        parsed = parse_callback_data(getattr(message, "callback_data", None))
        if parsed and parsed[0] == "snooze" and parsed[1].startswith("pft_"):
            from eva.bootstrap.personal_day import postpone_telegram
            return postpone_telegram(engine, FeedbackScope(tenant_id=tenant_id, installation_id=installation_id),
                                     principal_id, message, parsed[1])
        active = get_active_escalation_dispatcher()
        if active is not None:
            return active.make_telegram_callback_handler()(principal_id, message)
        parsed = parse_callback_data(getattr(message, "callback_data", None))
        if parsed is None:
            return "Onbekende knop."
        action, nid = parsed
        store = PostgresProactiveFeedbackStore(
            engine,
            scope=FeedbackScope(tenant_id=tenant_id, installation_id=installation_id),
        )
        updated = store.record_action(nid, principal_id=principal_id, action=action)
        if updated is None:
            return "Melding niet gevonden of behoort toe aan iemand anders."
        return {
            "execute": "Uitgevoerd.",
            "snooze": "Prima, ik stel dit even uit.",
            "dismiss": "Melding weggehaald.",
            "mute": "Begrepen, ik meld dit niet meer.",
        }.get(action, "Opgeslagen.")

    return _handle


async def run_embedded_telegram_ingress(
    *,
    engine: sa.Engine,
    runtime: Any,
    bot_token: str,
    bindings_file: str,
    pairing_secret_file: str,
    tenant_id: str,
    installation_id: str,
    stop_event: Event,
    pause_marker: Path | None = None,
    pocket_approval: PocketDeviceApproval | None = None,
) -> None:
    """Run aiogram-backed Telegram polling inside ``eva2-local-core`` lifespan."""
    pairing_secret = read_runtime_secret_file(
        pairing_secret_file,
        setting_name="EVA_TELEGRAM_PAIRING_SECRET_FILE",
    ).encode("utf-8")
    polling = TelegramPollingSession()
    provider = TelegramBotApiAdapter(
        polling=polling,
        bot_token=bot_token,
        api_base_url=os.environ.get("EVA_TELEGRAM_API_BASE_URL", "https://api.telegram.org"),
        timeout_seconds=5,
        allow_callbacks=True,
    )
    core = InProcessLivingCoreTurnAdapter(
        runtime,
        tenant_id=tenant_id,
        installation_id=installation_id,
        photo_sender=provider,
    )
    bindings_path = Path(bindings_file)
    person_directory = PersonDirectoryTelegramBridge(
        engine=engine,
        provider=provider,
        bindings_file=bindings_path,
    )
    try:
        await asyncio.to_thread(person_directory.bootstrap)
    except Exception:
        pass
    loaded_mtime: tuple[int, int] | None = None
    loaded_hh_mtime: int = person_directory.hh_state_mtime_ns()
    worker: TelegramIngressWorker | None = None

    try:
        while not stop_event.is_set():
            if pause_marker is not None and pause_marker.is_file():
                await asyncio.sleep(1.0)
                continue
            try:
                cur_hh_mtime = person_directory.hh_state_mtime_ns()
                if cur_hh_mtime != loaded_hh_mtime:
                    await asyncio.to_thread(person_directory.sync_all)
                    loaded_hh_mtime = cur_hh_mtime
                if not bindings_path.is_file():
                    await asyncio.sleep(1.0)
                    continue
                cur_b_mtime = bindings_path.stat().st_mtime_ns
                cur_pair = (cur_b_mtime, cur_hh_mtime)
                if worker is None or cur_pair != loaded_mtime:
                    worker = _compose_worker(
                        engine=engine,
                        provider=provider,
                        core=core,
                        bindings_reader=lambda: load_principal_bindings(bindings_file),
                        pairing_secret=pairing_secret,
                        tenant_id=tenant_id,
                        installation_id=installation_id,
                        pocket_approval=pocket_approval,
                        person_directory=person_directory,
                    )
                    loaded_mtime = cur_pair
                await asyncio.to_thread(worker.run_once_interruptible, stop_event)
            except asyncio.CancelledError:
                stop_event.set()
                raise
            except Exception as error:
                if stop_event.is_set():
                    break
                _log_redacted_retry(error)
                await asyncio.sleep(2.0)
    finally:
        await asyncio.to_thread(polling.close)


def main() -> int:
    database_dsn = read_runtime_secret_file(
        _required_environment("EVA_DATABASE_DSN_FILE"),
        setting_name="EVA_DATABASE_DSN_FILE",
    )
    token = read_runtime_secret_file(
        _required_environment("EVA_TELEGRAM_BOT_TOKEN_FILE"),
        setting_name="EVA_TELEGRAM_BOT_TOKEN_FILE",
    )
    pairing_secret = read_runtime_secret_file(
        _required_environment("EVA_TELEGRAM_PAIRING_SECRET_FILE"),
        setting_name="EVA_TELEGRAM_PAIRING_SECRET_FILE",
    ).encode("utf-8")
    tenant_id = _required_environment("EVA_RUNTIME_TENANT_ID")
    installation_id = _required_environment("EVA_RUNTIME_INSTALLATION_ID")
    bindings_file_env = _required_environment("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE")
    engine = sa.create_engine(
        sqlalchemy_postgres_dsn(database_dsn),
        pool_pre_ping=True,
        connect_args={
            "prepare_threshold": None,
            "options": "-c plan_cache_mode=force_custom_plan",
        },
    )
    polling = TelegramPollingSession()
    provider = TelegramBotApiAdapter(
        polling=polling,
        bot_token=token,
        api_base_url=os.environ.get(
            "EVA_TELEGRAM_API_BASE_URL", "https://api.telegram.org"
        ),
        timeout_seconds=10,
        allow_callbacks=True,
    )
    core = LivingCoreTurnHttpAdapter(
        base_url=os.environ.get("EVA_LIVING_CORE_URL", "http://core:8080"),
        tenant_id=tenant_id,
        installation_id=installation_id,
    )
    person_directory = PersonDirectoryTelegramBridge(
        engine=engine,
        provider=provider,
        bindings_file=bindings_file_env,
    )
    try:
        person_directory.bootstrap()
    except Exception:
        pass
    worker = _compose_worker(
        engine=engine,
        provider=provider,
        core=core,
        bindings_reader=lambda: load_principal_bindings(bindings_file_env),
        pairing_secret=pairing_secret,
        tenant_id=tenant_id,
        installation_id=installation_id,
        person_directory=person_directory,
    )
    bindings_path_main = Path(bindings_file_env)
    loaded_hh_main = person_directory.hh_state_mtime_ns()
    loaded_b_main = bindings_path_main.stat().st_mtime_ns if bindings_path_main.is_file() else 0
    stop = Event()

    def request_stop(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        while not stop.is_set():
            try:
                cur_hh_m = person_directory.hh_state_mtime_ns()
                if cur_hh_m != loaded_hh_main:
                    person_directory.sync_all()
                    loaded_hh_main = cur_hh_m
                cur_b_m = bindings_path_main.stat().st_mtime_ns if bindings_path_main.is_file() else 0
                if cur_b_m and cur_b_m != loaded_b_main:
                    worker = _compose_worker(
                        engine=engine,
                        provider=provider,
                        core=core,
                        bindings_reader=lambda: load_principal_bindings(bindings_file_env),
                        pairing_secret=pairing_secret,
                        tenant_id=tenant_id,
                        installation_id=installation_id,
                        person_directory=person_directory,
                    )
                    loaded_b_main = cur_b_m
                worker.run_once_interruptible(stop)
            except Exception as error:
                _log_redacted_retry(error)
                if stop.wait(2):
                    break
    finally:
        try:
            polling.close()
        finally:
            engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "InProcessLivingCoreTurnAdapter",
    "load_principal_bindings",
    "main",
    "run_embedded_telegram_ingress",
]
