"""Trusted Telegram ingress and crash-bounded reply delivery."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext
from threading import Event, Lock
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import hashlib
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
_DRAFT_CHUNK_CHARACTERS = 256
_DRAFT_MINIMUM_INTERVAL_SECONDS = 1.0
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
        if self.update_id < 0 or self.message_id < 1 or self.sender_id < 1:
            raise ValueError("Telegram ingress identity is invalid")
        if (
            not self.chat_id
            or len(self.chat_id) > 32
            or not self.chat_id.lstrip("-").isdigit()
        ):
            raise ValueError("Telegram ingress chat is invalid")
        if (
            self.occurred_at.tzinfo is None
            or self.occurred_at.utcoffset() != UTC.utcoffset(self.occurred_at)
        ):
            raise ValueError("Telegram ingress timestamp must be UTC")
        if self.occurred_at.microsecond:
            raise ValueError("Telegram ingress timestamp must use whole seconds")
        if self.text is not None and (not self.text.strip() or len(self.text) > 4096):
            raise ValueError("Telegram ingress text is invalid")
        if self.callback_data is not None and len(self.callback_data) > 256:
            raise ValueError("Telegram callback data is invalid")
        if self.print_photo is not None and (
            self.chat_id != str(self.sender_id) or self.callback_query_id is not None
            or self.reply_context is not None or not self.text or self.text.startswith("/")
        ):
            raise ValueError("Photo reading requires an independent private request")
        quote = self.reply_context
        if quote is not None and (
            self.chat_id != str(self.sender_id) or self.callback_query_id is not None
            or self.callback_data is not None or not self.text
            or not isinstance(quote, ConversationReplyContext)
            or not re.fullmatch(rf"telegram:{self.chat_id}:[1-9][0-9]*", quote.source_ref)
            or int(quote.source_ref.rsplit(":", 1)[1]) >= self.message_id
            or quote.occurred_at > self.occurred_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            or not safe_quotation(quote.text)
        ):
            raise ValueError("Telegram reply context is invalid")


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
    words = " ".join(text.casefold().split()).strip(" .!,…")
    if words in {"begin hier niet meer over", "kom hier niet meer op terug", "dit wil ik niet meer horen"}:
        return "mute"
    if words in {"je mag hier weer over beginnen", "je mag hier weer op terugkomen"}:
        return "resume"
    if words in {"hoeft niet meer", "dat hoeft niet meer", "is al geregeld", "al geregeld", "is al klaar",
                 "is al gelukt", "al gedaan", "laat maar", "laat maar zitten"}:
        return "dismiss"
    if words in {"nu niet", "later", "liever later", "vraag het later nog eens", "straks", "nu even niet"}:
        return "later"
    return None


@dataclass(frozen=True, slots=True)
class TelegramPrincipalBinding:
    telegram_user_id: int
    principal_id: str
    allowed_chat_ids: tuple[str, ...]
    principal_binding_id: str | None = None

    def __post_init__(self) -> None:
        if self.telegram_user_id < 1 or not _PRINCIPAL.fullmatch(self.principal_id):
            raise ValueError("Telegram principal binding is invalid")
        if self.principal_binding_id is not None:
            try:
                UUID(self.principal_binding_id)
            except ValueError as error:
                raise ValueError("Telegram principal binding ID is invalid") from error
        if not self.allowed_chat_ids:
            raise ValueError("Telegram principal binding has no allowed chat")
        normalized = tuple(sorted(set(self.allowed_chat_ids)))
        if normalized != self.allowed_chat_ids or any(
            not value or len(value) > 32 or not value.lstrip("-").isdigit()
            for value in normalized
        ):
            raise ValueError("Telegram principal chat binding is invalid")


class TelegramPrincipalBindings:
    def __init__(self, bindings: tuple[TelegramPrincipalBinding, ...]) -> None:
        if not bindings:
            raise ValueError("Telegram principal bindings are empty")
        users = [item.telegram_user_id for item in bindings]
        if len(set(users)) != len(users):
            raise ValueError("Telegram principal bindings are ambiguous")
        self._by_user = {item.telegram_user_id: item for item in bindings}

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
        return any(
            binding.principal_id == principal_id
            and binding.principal_binding_id == str(principal_binding_id)
            for binding in self._by_user.values()
        )

    def private_bridge_principal(
        self, *, principal_id: str, principal_binding_id: UUID
    ) -> str | None:
        """Resolve one trusted private bridge alias, never a browser-supplied ID."""
        matches = [
            item for item in self._by_user.values()
            if item.principal_id == principal_id
            and item.principal_binding_id == str(principal_binding_id)
            and str(item.telegram_user_id) in item.allowed_chat_ids
        ]
        if len(matches) > 1:
            raise ValueError("owner private bridge binding is ambiguous")
        return f"telegram:{matches[0].telegram_user_id}" if matches else None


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
        if active is None:
            return
        current, principal_id, audience = active
        offset = self._store.next_offset()
        provider = self._provider
        updates = (
            provider.poll_control(offset=offset)
            if isinstance(provider, _TelegramControlPollingPort)
            else provider.poll(offset=offset)
        )
        for message in sorted(updates, key=lambda item: item.update_id):
            if (message.update_id <= current.update_id
                    or message.sender_id != current.sender_id or message.chat_id != current.chat_id
                    or (message.reply_context is not None and message.reply_context.source_ref
                        != f"telegram:{current.chat_id}:{current.message_id}")
                    or message.unresolved_stop_target
                    or message.text is None or message.text.strip().casefold() not in STOP_COMMANDS):
                continue
            if audience.kind == "telegram_group":
                live = self._bindings_reader() if self._bindings_reader is not None else self._bindings
                resolved, conflict = self._resolve_principal(message, bindings=live)
                if conflict or resolved != principal_id:
                    continue
                consent = (None if self._group_consent is None else self._group_consent.active_reference(
                    principal_id=principal_id, group_chat_id=message.chat_id, now=self._now(),
                ))
                if consent != audience.consent_ref:
                    continue
            elif not self._private_recipient_current(message, principal_id, self._bindings):
                # The control poll can outlive the private grant of the active turn.
                continue
            # Prevent moving on to another ordinary message during this control
            # call. The current provider request itself may still finish.
            with self._active_lock:
                if self._active_reply != active:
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
        deferred: dict[str, int] = {}
        finished = getattr(self._store, "update_finished", None)
        for message in sorted(updates, key=lambda item: item.update_id):
            if callable(finished) and finished(message) is True:
                continue
            if (message.chat_id in deferred and message.callback_query_id is None
                    and (message.text or "").strip().lower() not in STOP_COMMANDS):
                hold = getattr(self._store, "hold_offset", None)
                if not callable(hold):
                    break
                hold(message.update_id, now=self._now())
                continue
            # The long poll or a previous turn in the batch can outlive a grant.
            if self._bindings_reader is not None:
                self._bindings = self._bindings_reader()
            if message.callback_query_id is not None:
                # A pending earlier update can hold the poll offset back.
                seen = getattr(self._store, "callback_handled", None)
                if callable(seen) and seen(message) is True:
                    continue
                principal_id, identity_conflict = self._resolve_principal(message)
                answer_fn = getattr(self._provider, "answer_callback_query", None)
                clear_fn = getattr(self._provider, "clear_inline_keyboard", None)
                if (
                    identity_conflict
                    or principal_id is None
                    or message.chat_id != str(message.sender_id)
                ):
                    self._store.reject(message, reason="callback_not_authorized")
                    if callable(answer_fn):
                        answer_fn(message.callback_query_id, "Niet toegestaan.")
                    continue
                ack = "Opgeslagen."
                handled_ok = False
                if self._callback_handler is not None:
                    try:
                        res_ack = self._callback_handler(principal_id, message)
                        if res_ack:
                            ack = res_ack
                        low = ack.lower()
                        handled_ok = not any(
                            w in low for w in ("niet gevonden", "toegestaan", "mislukt", "onbekende", "ongeldig")
                        )
                    except Exception:
                        ack = "Actie mislukt."
                        handled_ok = False
                # The button action is complete even if Telegram rejects
                # its transient confirmation or keyboard update.
                self._store.reject(message, reason="callback_query_handled")
                if callable(answer_fn):
                    answer_fn(message.callback_query_id, ack)
                if callable(clear_fn) and handled_ok:
                    clear_fn(message.chat_id, message.message_id)
                continue
            if message.text is None:
                self._store.reject(message, reason="unsupported_non_text_message")
                continue
            raw_message = message
            confirmation = message if is_pocket_confirmation(message.text) else None
            is_invite_text = (
                confirmation is None
                and _INVITE_START.fullmatch(message.text.strip()) is not None
            )
            is_secret_slash = (
                confirmation is None
                and not is_invite_text
                and _KLUIS_SECRET.match(message.text.strip()) is not None
            )
            invite_attempt = (
                raw_message
                if (
                    is_invite_text
                    and self._person_directory is not None
                    and message.chat_id == str(message.sender_id)
                )
                else None
            )
            if confirmation is not None:
                # Store and deliver only the redacted update; never send raw codes to Core.
                message = replace(message, text=_POCKET_CONFIRM_REDACTED)
            elif is_invite_text:
                message = replace(message, text=_INVITE_START_REDACTED)
            elif is_secret_slash:
                message = replace(message, text=_KLUIS_SECRET_REDACTED)
            elif message.text is not None:
                scrubbed_in = _VAULT_FILL_TOKEN_INLINE.sub(
                    "vlt_[REDACTED]",
                    _INVITE_TOKEN_INLINE.sub("inv_[REDACTED]", message.text),
                )
                if scrubbed_in != message.text:
                    message = replace(message, text=scrubbed_in)

            command = (message.text or "").strip()
            principal_id, identity_conflict = self._resolve_principal(message)
            if confirmation is not None and (
                message.chat_id != str(message.sender_id)
                or self._bindings.resolve_binding_id(message.sender_id, message.chat_id) is None
            ):
                self._store.reject(message, reason="sender_or_chat_not_authorized")
                continue
            if identity_conflict:
                self._store.reject(message, reason="sender_or_chat_not_authorized")
                continue
            pairing_started = False
            if invite_attempt is not None and self._person_directory is not None:
                redeemed = self._person_directory.try_redeem_invite(
                    invite_attempt, now=self._now()
                )
                if redeemed is not None:
                    new_pid, welcome_text, updated_bindings = redeemed
                    if updated_bindings is not None:
                        self._bindings = updated_bindings
                    principal_id = new_pid
                    audience = MemoryAudience.private_person(principal_id=principal_id)
                    reply = self._local_reply(message, welcome_text)
                elif principal_id is None:
                    self._store.reject(message, reason="sender_or_chat_not_authorized")
                    continue
                else:
                    audience = MemoryAudience.private_person(principal_id=principal_id)
                    reply = self._local_reply(
                        message,
                        "Deze uitnodigingslink is ongeldig, verlopen of al gebruikt.",
                    )
            elif principal_id is None:
                if self._pairing is None or command != "/link":
                    self._store.reject(message, reason="sender_or_chat_not_authorized")
                    continue
                text = self._pairing.begin(
                    update_id=message.update_id,
                    sender_id=message.sender_id,
                    chat_id=message.chat_id,
                    now=self._now(),
                )
                if text is None:
                    self._store.reject(message, reason="sender_or_chat_not_authorized")
                    continue
                pairing_started = True
                principal_id = f"pairing:{message.sender_id}"
                audience = MemoryAudience.private_person(principal_id=principal_id)
                reply = self._local_reply(message, text)
            else:
                audience = MemoryAudience.private_person(principal_id=principal_id)
                reply = None
            admitted_bindings = self._bindings
            # Pin the authority before any work. A crash can precede the first
            # prepared reply, and the same person can acquire a different grant.
            private_grant = None
            if message.chat_id == str(message.sender_id) and not pairing_started:
                private_grant = admitted_bindings.private_grant(message.sender_id)
            job = self._store.admit(message, principal_id=principal_id, private_grant=private_grant)
            if job is None:
                continue
            elapsed_ms = usage = None
            outgoing_text: str | None = None
            on_delivered = None
            if job.reply is None:
                started = monotonic()
                if job.phase == "command_claimed":
                    if job.command_deadline is not None and job.command_deadline > self._now():
                        deferred[message.chat_id] = 3
                        continue
                    reply = self._local_reply(
                        message, "Ik kan niet controleren of de wijziging is gelukt. "
                        "Ik voer de opdracht niet opnieuw uit. Controleer de huidige instelling.",
                    )
                elif (reply is None and self._person_directory is not None
                      and message.chat_id == str(message.sender_id) and command
                      and command.split(maxsplit=1)[0].split("@", 1)[0].lower() in _DIRECTORY_MUTATIONS):
                    claim_command = getattr(self._store, "claim_command", None)
                    if callable(claim_command):
                        claimed_command = claim_command(job, now=self._now())
                        if not isinstance(claimed_command, TelegramIngressJob):
                            raise RuntimeError("Telegram command admission is unavailable")
                        job = claimed_command
                try:
                    if message.chat_id.startswith("-"):
                        consent_ref = self._group_reference(message, principal_id)
                        if consent_ref is None:
                            self._store.reject_admitted(job, reason="group_consent_required", now=self._now())
                            continue
                        audience = MemoryAudience.telegram_group(
                            principal_id=principal_id, group_chat_id=message.chat_id, consent_ref=consent_ref,
                        )
                    if reply is None and audience.kind == "private_person":
                        reply = self._private_command_reply(raw_message, message, command, admitted_bindings)
                    if message.print_photo is not None:
                        # Keep OCR out of commands, tools and memory until the person replies.
                        read = getattr(self._provider, "read_print", None)
                        reply = self._local_reply(message, str(read(message)) if callable(read) else
                                                  "Plak de tekst van de foto hier, dan kijk ik mee.")
                    elif confirmation is not None:
                        reply = self._pocket_confirmation_reply(confirmation, principal_id)
                    if reply is None and message.unresolved_stop_target:
                        reply = self._local_reply(message,
                            "Welke opdracht wil je stoppen? Ik kan dit bericht niet aan één taak koppelen.")
                    reply = (
                        reply
                        if reply is not None
                        else self._private_group_consent_reply(
                            message, principal_id=principal_id
                        )
                    )
                    reply = (
                        reply
                        if reply is not None
                        else self._delegated_work_reply(
                            message,
                            principal_id=principal_id,
                            audience=audience,
                        )
                    )
                    v_before = (
                        self._pending_vault_marker_reader()
                        if (
                            reply is None
                            and audience.kind == "private_person"
                            and self._pending_vault_marker_reader is not None
                        )
                        else ""
                    )
                    had_reply_before_core = reply is not None
                    reply = (
                        reply
                        if reply is not None
                        else self._core_reply_with_optional_draft(
                            message, principal_id=principal_id, audience=audience
                        )
                    )
                except Exception as error:
                    if job.phase == "command_claimed":
                        # Preserve the durable fence, including when a local
                        # command raised after applying its change.
                        deferred[message.chat_id] = 3
                        continue
                    self._store.fail_processing(job, error, now=self._now())
                    return "processing_failed"
                elapsed_ms, usage = (monotonic() - started) * 1000, getattr(reply, "model_usage", None)
                outgoing_text = reply.text
                if (
                    not had_reply_before_core
                    and audience.kind == "private_person"
                    and self._pending_vault_link_provider is not None
                ):
                    try:
                        bound = getattr(reply, "vault_request_id", None)
                        v_link = self._pending_vault_link_provider(principal_id, f"bound:{bound}" if bound else v_before)
                        if v_link:
                            suffix = f"\n\n🔐 Vul de gegevens veilig in via deze eenmalige thuislink (10 min geldig):\n{v_link}"
                            if len(outgoing_text) + len(suffix) <= TELEGRAM_MAXIMUM_TEXT_CHARACTERS:
                                outgoing_text = outgoing_text + suffix
                    except Exception:
                        pass
                stored_text = _VAULT_FILL_TOKEN_INLINE.sub(
                    "vlt_[REDACTED]",
                    _INVITE_TOKEN_INLINE.sub("inv_[REDACTED]", reply.text),
                )
                if message.print_photo is not None:
                    # Only the current live delivery gets the unconfirmed text.
                    stored_text = "De tekst van je foto is na de herstart weg. Stuur de uitsnede nog eens."
                elif reply.ephemeral:
                    on_delivered = reply.on_delivered
                    stored_text = "Vraag je privéoverzicht na de herstart nog eens op."
                stored_reply = (
                    reply
                    if stored_text == reply.text and reply.on_delivered is None
                    else TelegramCoreReply(
                        reply.conversation_id,
                        reply.message_id,
                        stored_text,
                        hashlib.sha256(stored_text.encode("utf-8")).hexdigest(),
                    )
                )
                if audience.kind == "telegram_group" and audience.consent_ref is not None:
                    stored_reply = replace(stored_reply, group_consent_operation=audience.consent_ref.operation_id)
                elif message.chat_id == str(message.sender_id):
                    binding_id = admitted_bindings.resolve_binding_id(message.sender_id, message.chat_id)
                    stored_reply = replace(stored_reply, private_binding_id=str(binding_id) if binding_id else None)
                job = self._store.prepare_reply(job, stored_reply, now=self._now())
            try:
                claimed = self._claim_current_reply(job, message, admitted_bindings, pairing_started)
            except TelegramProviderRateLimited as error:
                deferred[message.chat_id] = error.retry_after_seconds
                continue
            if claimed is None:
                continue
            deliver_text = (
                outgoing_text
                if outgoing_text is not None
                else (claimed.reply.text if claimed.reply is not None else "")
            )
            private_text = (message.chat_id == str(message.sender_id) and bool(command)
                            and not command.startswith("/") and confirmation is None
                            and not is_invite_text and message.print_photo is None)
            try:
                provider_message_id = self._provider.send_reply(
                    message, deliver_text
                )
            except Exception as error:
                # A confirmed refusal permits another attempt at just the
                # saved private reply. Never retain one-time or group content.
                defer = getattr(self._store, "defer_delivery", None)
                if (isinstance(error, TelegramProviderRateLimited) and callable(defer)
                        and private_text
                        and on_delivered is None and claimed.reply is not None
                        and claimed.reply.text == deliver_text):
                    defer(claimed, error, now=self._now())
                    deferred[message.chat_id] = error.retry_after_seconds
                    continue
                self._store.mark_delivery_ambiguous(claimed, error, now=self._now())
                return "delivery_ambiguous"
            self._store.acknowledge_delivery(
                claimed, provider_message_id, now=self._now()
            )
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
                self._observed_stops.discard(message.update_id)
        if deferred:
            raise _ReplyDeferred(min(deferred.values()))
        return "processed"

    def _claim_current_reply(
        self, job: TelegramIngressJob, message: TelegramInboundMessage,
        admitted_bindings: TelegramPrincipalBindings, pairing_started: bool,
    ) -> TelegramIngressJob | None:
        # Recheck after slow work and after restart. A new grant cannot
        # authorize an old reply. Never relabel a possibly sent message.
        group = message.chat_id.startswith("-")
        operation = job.reply.group_consent_operation if job.reply else None
        if group and job.phase != "delivery_claimed":
            live = self._group_reference(message, job.principal_id)
            if live is None or live.operation_id != operation:
                self._store.reject_admitted(job, reason="group_consent_required", now=self._now())
                return None
        if (message.chat_id == str(message.sender_id) and not pairing_started
                and job.phase != "delivery_claimed"):
            if job.reply is None or not self._private_recipient_current(
                message, job.principal_id, admitted_bindings, prepared=job.reply,
            ):
                self._store.reject(message, reason="sender_or_chat_not_authorized")
                return None
        claimed = self._store.claim_delivery(job, now=self._now())
        if claimed is None:
            return None
        if group or (message.chat_id == str(message.sender_id) and not pairing_started):
            # A database wait may outlive either grant. Only release a fresh,
            # unsent claim, never a possibly delivered one recovered after restart.
            try:
                if group:
                    bindings = self._bindings_reader() if self._bindings_reader else self._bindings
                    principal, conflict = self._resolve_principal(message, bindings=bindings)
                    live = self._group_reference(message, claimed.principal_id)
                    current = (not conflict and principal == claimed.principal_id == job.principal_id
                               and claimed.reply is not None and operation is not None and live is not None
                               and live.principal_id == principal and live.group_chat_id == message.chat_id
                               and live.operation_id == operation == claimed.reply.group_consent_operation)
                else:
                    current = self._private_recipient_current(
                        message, claimed.principal_id, admitted_bindings, prepared=claimed.reply)
            except Exception:
                release = getattr(self._store, "finish_unsent", None)
                if callable(release):
                    release(claimed, retry=True, now=self._now())
                raise
            if not current:
                finish = getattr(self._store, "finish_unsent", None)
                if not callable(finish):
                    raise PermissionError("Telegram recipient changed before sending")
                finish(claimed, retry=False, now=self._now())
                return None
        return claimed

    def _private_command_reply(
        self, raw: TelegramInboundMessage, message: TelegramInboundMessage, command: str,
        admitted: TelegramPrincipalBindings,
    ) -> TelegramCoreReply | None:
        # A previous update can hold the poll offset back. Execute commands
        # only after admission, never when replaying a prepared reply.
        match = _LINK_CONFIRM.fullmatch(command)
        if self._pairing is not None and match is not None:
            # The pairing store was constructed from the startup grant. Match
            # admission too, even if the file changed twice during a single poll.
            sender, chat = message.sender_id, message.chat_id
            if (admitted.resolve(sender, chat) != self._pairing_bindings.resolve(sender, chat)
                    or admitted.private_grant(sender) != self._pairing_bindings.private_grant(sender)):
                return self._local_reply(message, "Je koppeling is gewijzigd. Vraag een nieuwe code aan.")
            return self._local_reply(message, self._pairing.confirm(
                code=match.group(1), sender_id=message.sender_id,
                chat_id=message.chat_id, now=self._now(),
            ))
        if self._person_directory is not None and (raw.text or "").strip().startswith("/"):
            result = self._person_directory.handle_command(raw, now=self._now())
            if result is not None:
                text, bindings = result
                if bindings is not None:
                    self._bindings = bindings
                return self._local_reply(message, text)
        return None

    def _group_reference(self, message: TelegramInboundMessage, principal_id: str):
        if self._group_consent is None:
            return None
        return self._group_consent.active_reference(
            principal_id=principal_id, group_chat_id=message.chat_id, now=self._now(),
        )

    def _pocket_confirmation_reply(
        self, message: TelegramInboundMessage, principal_id: str,
    ) -> TelegramCoreReply:
        handler = self._pocket_confirmation
        if handler is None:
            return self._local_reply(message, "Privé-Pocket bevestigen is nog niet beschikbaar.")
        try:
            decision = handler(message, principal_id)
        except Exception:
            # The handler sees the code; its exception must not reach logs or storage.
            return self._local_reply(
                message, "De Pocket-bevestiging is tijdelijk niet te controleren.",
            )
        if decision == "approved":
            text = "Dit Pocket-toestel is als privé bevestigd."
        elif decision == "denied":
            text = "De Pocket-aanvraag is afgewezen."
        else:
            text = "Deze Pocket-code is ongeldig, verlopen of al verwerkt. Controleer de status in Pocket."
        return self._local_reply(message, text)

    def _core_reply_with_optional_draft(
        self, message: TelegramInboundMessage, *, principal_id: str, audience: MemoryAudience,
    ) -> TelegramCoreReply:
        with self._active_lock:
            self._active_reply = (message, principal_id, audience)
        try:
            return self._respond_core(message, principal_id=principal_id, audience=audience)
        finally:
            with self._active_lock:
                self._active_reply = None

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
            pending: Future[None] | None = None
            disabled = False
            accumulated = ""
            last_draft_length = 0

            def settle(*, wait=False) -> bool:
                nonlocal pending, disabled
                if pending is None:
                    return not disabled
                if not wait and not pending.done():
                    return False
                try:
                    pending.result()
                except TelegramProviderRateLimited as error:
                    self._next_draft_at = max(self._next_draft_at, self._draft_clock() + error.retry_after_seconds)
                    disabled = True
                except Exception:
                    disabled = True
                pending = None
                return not disabled

            admitted_bindings = self._bindings

            def send_draft(text: str) -> None:
                # Check in the sending thread, after any wait in the draft queue.
                if not self._private_recipient_current(message, principal_id, admitted_bindings):
                    raise PermissionError("Telegram draft recipient changed")
                drafts.send_reply_draft(message, text)

            def submit(text: str, now: float) -> bool:
                nonlocal pending
                self._next_draft_at = now + _DRAFT_MINIMUM_INTERVAL_SECONDS
                try:
                    if worker is not None:
                        pending = worker.submit(send_draft, text)
                    else:
                        send_draft(text)
                    return True
                except TelegramProviderRateLimited as error:
                    self._next_draft_at = max(self._next_draft_at, self._draft_clock() + error.retry_after_seconds)
                except Exception:
                    pass
                return False

            def publish(delta: str) -> None:
                nonlocal accumulated, disabled, last_draft_length
                accumulated += delta
                if (disabled or len(accumulated) > TELEGRAM_MAXIMUM_TEXT_CHARACTERS
                        or not accumulated.strip() or (last_draft_length
                        and len(accumulated) - last_draft_length < _DRAFT_CHUNK_CHARACTERS)):
                    return
                current = self._draft_clock()
                if current < self._next_draft_at or not settle():
                    return
                if submit(accumulated, current):
                    last_draft_length = len(accumulated)
                else:
                    disabled = True

            if not submit("", draft_now):
                return self._core.respond(message, principal_id=principal_id, audience=audience)
            try:
                return self._streaming_core.respond_stream(
                    message, principal_id=principal_id, audience=audience, on_delta=publish)
            finally:
                # A slow draft must never arrive after the final answer. A
                # late rate limit applies to the next turn, never a core retry.
                settle(wait=True)

    def _delegated_work_reply(
        self,
        message: TelegramInboundMessage,
        *,
        principal_id: str,
        audience: MemoryAudience,
    ) -> TelegramCoreReply | None:
        if (
            self._delegated_work_commands is None
            or self._tenant_id is None
            or self._installation_id is None
            or message.text is None
            or audience.kind != "private_person"
        ):
            return None
        reply = self._delegated_work_commands.handle(
            ConversationTurn.private(
                tenant_id=self._tenant_id,
                installation_id=self._installation_id,
                principal_id=principal_id,
                conversation_id=f"telegram:{message.chat_id}",
                message_id=f"telegram:{message.chat_id}:{message.message_id}",
                text=message.text,
                reply_context=message.reply_context,
                occurred_at=message.occurred_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
            principal_binding_id=self._bindings.resolve_binding_id(
                message.sender_id, message.chat_id
            ),
        )
        if reply is None:
            return None
        return TelegramCoreReply(
            reply.conversation_id,
            reply.message_id,
            reply.text,
            reply.text_sha256, model_usage=getattr(reply, "model_usage", None),
        )

    def _private_recipient_current(
        self, message: TelegramInboundMessage, principal_id: str,
        admitted: TelegramPrincipalBindings, *, prepared: TelegramCoreReply | None = None,
    ) -> bool:
        # A failed read must leave the prepared reply unclaimed for a later poll.
        live = self._bindings_reader() if self._bindings_reader is not None else self._bindings
        sender, chat = message.sender_id, message.chat_id
        current, conflict = self._resolve_principal(message, bindings=live)
        if conflict or current != principal_id:
            return False
        # A dynamic pairing must not silently replace a revoked static grant.
        if admitted.resolve(sender, chat) != live.resolve(sender, chat):
            return False
        binding_id = live.resolve_binding_id(sender, chat)
        if binding_id != admitted.resolve_binding_id(sender, chat):
            return False
        return prepared is None or prepared.private_binding_id == (str(binding_id) if binding_id else None)

    def _resolve_principal(
        self, message: TelegramInboundMessage, *, bindings: TelegramPrincipalBindings | None = None,
    ) -> tuple[str | None, bool]:
        bindings = bindings if bindings is not None else self._bindings
        static_sender_principal = bindings.resolve_sender(message.sender_id)
        static_authorized_principal = bindings.resolve(
            message.sender_id, message.chat_id
        )
        dynamic_principal = (
            None
            if self._dynamic_bindings is None
            else self._dynamic_bindings.resolve(
                telegram_user_id=message.sender_id,
                chat_id=str(message.sender_id),
            )
        )
        if (
            static_sender_principal is not None
            and dynamic_principal is not None
            and static_sender_principal != dynamic_principal
        ):
            return None, True
        if static_authorized_principal is not None:
            return static_authorized_principal, False
        if message.chat_id == str(message.sender_id):
            return dynamic_principal, False
        return None, False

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
]
