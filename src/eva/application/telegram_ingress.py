"""Trusted Telegram ingress and crash-bounded reply delivery."""

from __future__ import annotations

from eva.application.task_runtime import engine

from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext
from threading import Event, Lock
from dataclasses import dataclass, field, replace  # noqa: F401 - native redaction
from datetime import UTC, datetime
import re
import logging
from time import monotonic
from typing import Any, Callable, Literal, Protocol, runtime_checkable
from uuid import UUID

from eva.application.conversation import ConversationModelUsage, ConversationTurn, GroundedReply
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.telegram_group_consent import TelegramGroupConsentResponder
from eva.application.telegram_pairing import (
    TelegramDynamicBindingResolverPort,
    TelegramPairingResponder,
)
from eva.application.memory_audience import MemoryAudience


_PRINCIPAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
_POCKET_CONFIRM = re.compile(r"/?(?i:pocket)\s+(?i:ja|nee)(?=\s|$)")
_POCKET_CONFIRM_REDACTED = "[Pocket-bevestiging]"
_INVITE_START = re.compile(r"^(?:/start(?:@[A-Za-z0-9_]+)?\s+)?inv_[A-Za-z0-9_-]{16,80}$")
_INVITE_START_REDACTED = "/start [uitnodiging-ingewisseld]"
_INVITE_TOKEN_INLINE = re.compile(r"inv_[A-Za-z0-9_-]{16,80}")
_VAULT_FILL_TOKEN_INLINE = re.compile(r"vlt_[A-Za-z0-9_-]{16,80}")
_KLUIS_SECRET = re.compile(r"^/(?:kluis|wachtwoord)(?:@[A-Za-z0-9_]+)?(?:\s+|$)", re.I)
_KLUIS_SECRET_REDACTED = "/kluis [geheim]"
PocketDecision = Literal["approved", "denied", "invalid"]


def is_pocket_confirmation(text: str) -> bool:
    """Reserve only the Pocket confirmation command, including malformed codes."""
    return _POCKET_CONFIRM.match(text.strip()) is not None


_LINK_CONFIRM = re.compile(r"^/link\s+(EVA-[A-Z2-9]{12})$")
TELEGRAM_MAXIMUM_TEXT_CHARACTERS = 4096
_DIRECTORY_MUTATIONS = frozenset({
    "/uitnodigen", "/intrekken", "/heractiveren", "/rol", "/woonplaats", "/eva",
    "/koppel", "/negeer", "/kamer", "/huisveld", "/kluis", "/wachtwoord",
})
STOP_COMMANDS = frozenset({"/stop", "stop deze opdracht", "stop deze opdracht."})


class TelegramProviderRateLimited(RuntimeError):
    """A Telegram provider asked the caller to pause before another attempt."""

    def __init__(self, retry_after_seconds: int) -> None:
        if type(retry_after_seconds) is not int or not 1 <= retry_after_seconds <= 86_400:
            raise ValueError("Telegram retry-after value is invalid")
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Telegram provider rate limit reached")


class _ReplyDeferred(TelegramProviderRateLimited):
    """The saved reply must wait, but incoming updates can still be polled."""


@dataclass(frozen=True, slots=True)
class TelegramInboundMessage:
    update_id: int
    chat_id: str
    message_id: int
    sender_id: int
    occurred_at: datetime
    text: str | None
    callback_query_id: str | None = None
    callback_data: str | None = None
    reply_context: ConversationReplyContext | None = field(default=None, repr=False)
    print_photo: tuple[str, int] | None = field(default=None, repr=False)
    unresolved_stop_target: bool = False

    def __post_init__(self) -> None:
        engine().dispatch_inbound(globals(), self)


_SENSITIVE_QUOTE = re.compile(
    r"(?im)^\s*/(?:kluis|wachtwoord|link|start|pocket)\b|\b(?:stem|pocket)\s+(?:ja|nee)\b"
    r"|\bEVA-[A-Z2-9]{12}\b|-----BEGIN [^\n]*PRIVATE KEY-----"
    r"|\b(?:wachtwoord|password|passphrase|api[ _-]?key|token|secret|pincode|inlogcode|koppelcode)\b"
    r"|\b(?:Bearer|Basic)\s+\S+|\b(?:gh[pousr]_|github_pat_|sk-|AIza)[a-z0-9_-]{16,}"
    r"|\b[0-9]{5,}:[a-z0-9_-]{24,}|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
)


def safe_quotation(text: str) -> bool:
    """Never reintroduce a pairing, confirmation or vault command from another turn."""
    return not (text.lstrip().startswith("/") or _SENSITIVE_QUOTE.search(text)
                or _INVITE_TOKEN_INLINE.search(text) or _VAULT_FILL_TOKEN_INLINE.search(text))


def private_response_kind(text: str) -> str | None:
    """Only unambiguous standalone responses. Never interpret new work or a bare yes."""
    return engine().dispatch_feedback(text)


@dataclass(frozen=True, slots=True)
class TelegramPrincipalBinding:
    telegram_user_id: int
    principal_id: str
    allowed_chat_ids: tuple[str, ...]
    principal_binding_id: str | None = None

    def __post_init__(self) -> None:
        engine().dispatch_binding(self, _PRINCIPAL, UUID)


class TelegramPrincipalBindings:
    def __init__(self, bindings: tuple[TelegramPrincipalBinding, ...]) -> None:
        if not bindings:
            raise ValueError("Telegram principal bindings are empty")
        # These indexes belong only to this validated file snapshot. The loader
        # reads and hashes the current file before it can return this object.
        self._by_user: dict[int, TelegramPrincipalBinding] = {}
        self._private_chats: dict[tuple[str, str], list[str]] = {}
        self._memory_targets: dict[str, tuple[str, str]] = {}
        for item in bindings:
            if item.telegram_user_id in self._by_user:
                raise ValueError("Telegram principal bindings are ambiguous")
            self._by_user[item.telegram_user_id] = item
            if item.principal_binding_id is None:
                continue
            pair = (item.principal_id, item.principal_binding_id)
            aliases = self._private_chats.setdefault(pair, [])
            # Preserve file order for a principal with multiple bindings.
            self._memory_targets.setdefault(item.principal_id, pair)
            if str(item.telegram_user_id) in item.allowed_chat_ids:
                alias = f"telegram:{item.telegram_user_id}"
                aliases.append(alias)
                self._memory_targets.setdefault(alias, pair)

    @property
    def bindings(self) -> tuple[TelegramPrincipalBinding, ...]:
        return tuple(self._by_user.values())

    def resolve(self, sender_id: int, chat_id: str) -> str | None:
        binding = self._by_user.get(sender_id)
        if binding is None or chat_id not in binding.allowed_chat_ids:
            return None
        return binding.principal_id

    def resolve_sender(self, sender_id: int) -> str | None:
        binding = self._by_user.get(sender_id)
        return None if binding is None else binding.principal_id

    def allowed_chat_ids(self, sender_id: int) -> tuple[str, ...]:
        binding = self._by_user.get(sender_id)
        return () if binding is None else binding.allowed_chat_ids

    def resolve_binding_id(self, sender_id: int, chat_id: str) -> UUID | None:
        binding = self._by_user.get(sender_id)
        if (
            binding is None
            or chat_id not in binding.allowed_chat_ids
            or binding.principal_binding_id is None
        ):
            return None
        return UUID(binding.principal_binding_id)

    def private_grant(self, sender_id: int) -> str:
        """Identify the route of an already authorized private sender."""
        if self.resolve(sender_id, str(sender_id)) is None:
            return "dynamic"
        binding = self.resolve_binding_id(sender_id, str(sender_id))
        return f"static:{binding}" if binding else "static:v1"

    def contains_binding(self, *, principal_id: str, principal_binding_id: UUID) -> bool:
        return (principal_id, str(principal_binding_id)) in self._private_chats

    def private_bridge_principal(
        self, *, principal_id: str, principal_binding_id: UUID
    ) -> str | None:
        """Resolve one trusted private bridge alias, never a browser-supplied ID."""
        matches = self._private_chats.get((principal_id, str(principal_binding_id)))
        if not matches:
            return None
        if len(matches) > 1:
            raise ValueError("owner private bridge binding is ambiguous")
        return matches[0]


def private_memory_target(principal_id: str, *, owner: UUID, binding: UUID,
                          bindings: TelegramPrincipalBindings | None) -> tuple[UUID, UUID]:
    """Select a reader identity. The reader still checks the current database authority."""
    owner_id = str(owner)
    alias = None if bindings is None else bindings.private_bridge_principal(
        principal_id=owner_id, principal_binding_id=binding)
    if principal_id == owner_id or (alias is not None and principal_id == alias):
        return owner, binding
    pair = None if bindings is None else bindings._memory_targets.get(principal_id)
    if pair is None:
        raise LookupError("private memory principal is not bound")
    try:
        return UUID(pair[0]), UUID(pair[1])
    except ValueError as exc:
        raise LookupError("private memory principal binding is invalid") from exc


@dataclass(frozen=True, slots=True)
class TelegramCoreReply:
    """Transient reply details are kept separate from the durable delivery claim."""

    conversation_id: str
    message_id: str
    text: str
    text_sha256: str
    ephemeral: bool = False
    # In-memory continuation only. Never serialize a callback into a prepared reply.
    on_delivered: Callable[[str], None] | None = field(default=None, repr=False, compare=False)
    vault_request_id: str | None = field(default=None, repr=False, compare=False)
    group_consent_operation: str | None = None
    private_binding_id: str | None = None
    # In-memory receipt only. Never infer earlier usage on recovery.
    model_usage: ConversationModelUsage | None = field(default=None, repr=False, compare=False)


Measurement = Callable[[str, str, float | None, ConversationModelUsage | None], None]


@dataclass(frozen=True, slots=True)
class TelegramIngressJob:
    message: TelegramInboundMessage
    principal_id: str
    phase: str
    revision: int
    reply: TelegramCoreReply | None = None
    command_deadline: datetime | None = None


class TelegramProviderPort(Protocol):
    def poll(self, *, offset: int) -> tuple[TelegramInboundMessage, ...]: ...

    def send_reply(self, message: TelegramInboundMessage, text: str) -> str: ...


@runtime_checkable
class _TelegramControlPollingPort(Protocol):
    def poll_control(self, *, offset: int) -> tuple[TelegramInboundMessage, ...]: ...


class TelegramReplyDraftPort(Protocol):
    def send_reply_draft(
        self, message: TelegramInboundMessage, text: str
    ) -> None: ...


class TelegramCorePort(Protocol):
    def stop_pending(self, message: TelegramInboundMessage, *, stop_message: TelegramInboundMessage, principal_id: str, audience: MemoryAudience) -> None: ...

    def respond(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
    ) -> TelegramCoreReply: ...


class TelegramStreamingCorePort(Protocol):
    def respond_stream(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
        on_delta: Callable[[str], None],
    ) -> TelegramCoreReply: ...


class TelegramDelegatedWorkCommandsPort(Protocol):
    def handle(
        self,
        turn: ConversationTurn,
        *,
        principal_binding_id: UUID | None,
    ) -> GroundedReply | None: ...


@runtime_checkable
class _OrderedIngressPort(Protocol):
    def processing_batch(self) -> AbstractContextManager[bool]: ...


class TelegramIngressStorePort(Protocol):
    def next_offset(self) -> int: ...

    def reject(self, message: TelegramInboundMessage, *, reason: str) -> str: ...

    def admit(
        self, message: TelegramInboundMessage, *, principal_id: str, private_grant: str | None = None
    ) -> TelegramIngressJob | None: ...

    def reject_admitted(
        self, job: TelegramIngressJob, *, reason: str, now: datetime
    ) -> str: ...

    def prepare_reply(
        self, job: TelegramIngressJob, reply: TelegramCoreReply, *, now: datetime
    ) -> TelegramIngressJob: ...

    def fail_processing(
        self, job: TelegramIngressJob, error: Exception, *, now: datetime
    ) -> None: ...

    def claim_delivery(
        self, job: TelegramIngressJob, *, now: datetime
    ) -> TelegramIngressJob | None: ...

    def acknowledge_delivery(
        self, job: TelegramIngressJob, provider_message_id: str, *, now: datetime
    ) -> None: ...

    def mark_delivery_ambiguous(
        self, job: TelegramIngressJob, error: Exception, *, now: datetime
    ) -> None: ...


class TelegramIngressWorker:
    """Process provider updates in order and never blindly resend after uncertainty."""

    def __init__(
        self,
        provider: TelegramProviderPort,
        core: TelegramCorePort,
        store: TelegramIngressStorePort,
        bindings: TelegramPrincipalBindings,
        pairing: TelegramPairingResponder | None = None,
        group_consent: TelegramGroupConsentResponder | None = None,
        dynamic_bindings: TelegramDynamicBindingResolverPort | None = None,
        delegated_work_commands: TelegramDelegatedWorkCommandsPort | None = None,
        tenant_id: str | None = None,
        installation_id: str | None = None,
        reply_drafts: TelegramReplyDraftPort | None = None,
        streaming_core: TelegramStreamingCorePort | None = None,
        draft_clock: Callable[[], float] = monotonic,
        pocket_confirmation: Callable[[TelegramInboundMessage, str], PocketDecision] | None = None,
        person_directory: Any | None = None,
        pending_vault_marker_reader: Callable[[], str] | None = None,
        pending_vault_link_provider: Callable[[str, str], str | None] | None = None,
        callback_handler: Callable[[str, TelegramInboundMessage], str | None] | None = None,
        on_private_delivery: Callable[[str, str], None] | None = None,
        bindings_reader: Callable[[], TelegramPrincipalBindings] | None = None,
        on_private_measurement: Measurement | None = None,
    ) -> None:
        if delegated_work_commands is not None and (
            tenant_id is None or installation_id is None
        ):
            raise ValueError("delegated Telegram commands require a fixed scope")
        self._provider = provider
        self._core = core
        self._store = store
        self._bindings: TelegramPrincipalBindings = bindings
        self._pairing_bindings = bindings
        self._bindings_reader = bindings_reader
        self._pairing = pairing
        self._group_consent = group_consent
        self._dynamic_bindings = dynamic_bindings
        self._delegated_work_commands = delegated_work_commands
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._on_private_delivery = on_private_delivery
        self._on_private_measurement = on_private_measurement
        self._reply_drafts = reply_drafts
        self._streaming_core = streaming_core
        self._draft_clock = draft_clock
        self._pocket_confirmation = pocket_confirmation
        self._person_directory = person_directory
        self._pending_vault_marker_reader = pending_vault_marker_reader
        self._pending_vault_link_provider = pending_vault_link_provider
        self._callback_handler = callback_handler
        self._next_draft_at = 0.0
        self._active_lock = Lock()
        self._active_reply: tuple[TelegramInboundMessage, str, MemoryAudience] | None = None
        self._observed_stops: set[int] = set()
        self._stop_offset: int | None = None

    @staticmethod
    def _now() -> datetime:
        return datetime.now(tz=UTC).replace(microsecond=0)

    def run_once_interruptible(self, shutdown: Event) -> str:
        """Keep polling stop requests during core I/O without acknowledging ahead.

        There is still exactly one normal batch and one delivery path. Lookahead
        never admits/delivers Telegram jobs or advances their durable offset.
        """
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-telegram") as executor:
            future = executor.submit(self.run_once)
            while not future.done() and not shutdown.wait(0.2):
                try:
                    self._poll_pending_stop()
                except Exception as error:
                    logging.getLogger(__name__).warning("Telegram stop lookahead failed: %s", type(error).__name__)
                    delay = error.retry_after_seconds if isinstance(error, TelegramProviderRateLimited) else 1
                    if shutdown.wait(delay):
                        break
            try:
                result = future.result()
                if result == "busy":
                    shutdown.wait(1)
                return result
            except _ReplyDeferred as error:
                # The durable deadline gates this send across restarts. Poll
                # for other recipients and STOP without spinning on the offset.
                shutdown.wait(min(3, error.retry_after_seconds))
                return "rate_limited"
            except TelegramProviderRateLimited as error:
                # The outer loop reloads bindings and the durable offset. Never
                # replay a send here or acknowledge an unread update.
                logging.getLogger(__name__).warning(
                    "Telegram polling paused for %ds", error.retry_after_seconds)
                shutdown.wait(error.retry_after_seconds)
                return "rate_limited"

    def _poll_pending_stop(self) -> None:
        with self._active_lock:
            active = self._active_reply
            offset = self._stop_offset
        if active is None:
            return
        current, principal_id, audience = active
        if offset is None:
            # The ordered worker cannot acknowledge this active message until
            # the core returns. Keep the durable floor, including older gaps.
            offset = self._store.next_offset()
            with self._active_lock:
                if self._active_reply is not active:
                    return
                self._stop_offset = offset
        provider = self._provider
        updates = (
            provider.poll_control(offset=offset)
            if isinstance(provider, _TelegramControlPollingPort)
            else provider.poll(offset=offset)
        )
        for message in sorted(updates, key=lambda item: item.update_id):
            native = engine()
            if not native.telegram_control_authorized(globals(), native, self, active, message):
                continue
            # Prevent moving on to another ordinary message during this control
            # call. The current provider request itself may still finish.
            with self._active_lock:
                if self._active_reply is not active:
                    return
                if message.update_id in self._observed_stops:
                    continue
                self._core.stop_pending(current, stop_message=message, principal_id=principal_id, audience=audience)
                self._observed_stops.add(message.update_id)

    def run_once(self) -> str:
        updates = self._provider.poll(offset=self._store.next_offset())
        if not updates:
            return "idle"
        # Poll outside the lock. A second consumer must not count contention
        # as a processing failure, change the offset or send a second reply.
        batch = self._store.processing_batch() if isinstance(self._store, _OrderedIngressPort) else nullcontext(True)
        with batch as acquired:
            if not acquired:
                return "busy"
            return self._process_updates(updates)

    def _process_updates(self, updates: tuple[TelegramInboundMessage, ...]) -> str:
        native = engine()
        ordered = sorted(updates, key=lambda message: message.update_id)
        return native.telegram_process(native, globals(), self, ordered)

    def _after_delivery(self, claimed, provider_message_id, private_text, elapsed_ms, usage, on_delivered):
        if private_text:
            try:
                if self._on_private_measurement is not None:
                    self._on_private_measurement(claimed.principal_id, claimed.message.chat_id, elapsed_ms, usage)
                elif self._on_private_delivery is not None:
                    self._on_private_delivery(claimed.principal_id, claimed.message.chat_id)
            except Exception as error:
                logging.getLogger(__name__).warning("Turn observation failed: %s", type(error).__name__)
        if on_delivered is not None:
            try:
                on_delivered(provider_message_id)
            except Exception:
                # Delivery is final. A missing local context must never resend a reply.
                pass
        with self._active_lock:
            self._observed_stops.discard(claimed.message.update_id)

    def _claim_current_reply(
        self, job: TelegramIngressJob, message: TelegramInboundMessage,
        admitted_bindings: TelegramPrincipalBindings, pairing_started: bool,
    ) -> TelegramIngressJob | None:
        return engine().telegram_claim(self, job, message, admitted_bindings, pairing_started)

    def _group_reference(self, message: TelegramInboundMessage, principal_id: str):
        if self._group_consent is None:
            return None
        return self._group_consent.active_reference(
            principal_id=principal_id, group_chat_id=message.chat_id, now=self._now(),
        )

    def _core_reply_with_optional_draft(
        self, message: TelegramInboundMessage, *, principal_id: str, audience: MemoryAudience,
    ) -> TelegramCoreReply:
        with self._active_lock:
            self._stop_offset = None
            self._active_reply = (message, principal_id, audience)
        try:
            return self._respond_core(message, principal_id=principal_id, audience=audience)
        finally:
            with self._active_lock:
                self._active_reply = None
                self._stop_offset = None

    def _respond_core(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
    ) -> TelegramCoreReply:
        if (
            audience.kind != "private_person"
            or self._reply_drafts is None
            or self._streaming_core is None
        ):
            return self._core.respond(
                message, principal_id=principal_id, audience=audience
            )
        draft_now = self._draft_clock()
        if draft_now < self._next_draft_at:
            return self._core.respond(
                message, principal_id=principal_id, audience=audience
            )
        drafts = self._reply_drafts
        concurrent = getattr(drafts, "concurrent_reply_drafts", False) is True
        lane = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-telegram-draft")
                if concurrent else nullcontext())
        # Only the ephemeral draft runs off-thread. The core stays on its
        # original thread with its identity, cancellation and streaming scopes.
        with lane as worker:
            admitted_bindings = self._bindings

            def send_draft(text: str) -> None:
                # Check in the sending thread, after any wait in the draft queue.
                if not self._private_recipient_current(message, principal_id, admitted_bindings):
                    raise PermissionError("Telegram draft recipient changed")
                drafts.send_reply_draft(message, text)

            publish = engine().TelegramDraft(self, worker, send_draft, TelegramProviderRateLimited)
            if not publish.begin(draft_now):
                return self._core.respond(message, principal_id=principal_id, audience=audience)
            try:
                return self._streaming_core.respond_stream(
                    message, principal_id=principal_id, audience=audience, on_delta=publish)
            finally:
                # A slow draft must never arrive after the final answer. A
                # late rate limit applies to the next turn, never a core retry.
                publish.finish()

    def _private_recipient_current(
        self, message: TelegramInboundMessage, principal_id: str,
        admitted: TelegramPrincipalBindings, *, prepared: TelegramCoreReply | None = None,
    ) -> bool:
        # A failed read must leave the prepared reply unclaimed for a later poll.
        live = self._bindings_reader() if self._bindings_reader is not None else self._bindings
        resolved = self._resolve_principal(message, bindings=live)
        return engine().dispatch_current(message, principal_id, admitted, live, resolved, prepared)

    def _resolve_principal(
        self, message: TelegramInboundMessage, *, bindings: TelegramPrincipalBindings | None = None,
    ) -> tuple[str | None, bool]:
        bindings = bindings if bindings is not None else self._bindings
        dynamic_principal = (
            None
            if self._dynamic_bindings is None
            else self._dynamic_bindings.resolve(
                telegram_user_id=message.sender_id,
                chat_id=str(message.sender_id),
            )
        )
        return engine().dispatch_recipient(message, bindings, dynamic_principal)

    @staticmethod
    def _local_reply(message: TelegramInboundMessage, text: str) -> TelegramCoreReply:
        import hashlib

        return TelegramCoreReply(
            f"telegram:{message.chat_id}",
            f"telegram:{message.chat_id}:{message.message_id}",
            text,
            hashlib.sha256(text.encode()).hexdigest(),
        )

    def _private_group_consent_reply(
        self, message: TelegramInboundMessage, *, principal_id: str
    ) -> TelegramCoreReply | None:
        if self._group_consent is None or message.chat_id != str(message.sender_id):
            return None
        text = self._group_consent.handle(
            text=message.text or "",
            principal_id=principal_id,
            allowed_group_chat_ids=self._bindings.allowed_chat_ids(message.sender_id),
            operation_id=f"telegram-group-consent:{message.update_id}",
            now=self._now(),
        )
        return None if text is None else self._local_reply(message, text)


__all__ = [
    "TelegramCorePort",
    "TelegramCoreReply",
    "TelegramInboundMessage",
    "TelegramIngressJob",
    "TelegramIngressStorePort",
    "TelegramIngressWorker",
    "TelegramPrincipalBinding",
    "TelegramPrincipalBindings",
    "TelegramProviderPort",
    "private_memory_target",
]
