"""Channel-neutral conversation boundary for Eva's Living Core."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace as replace
import hashlib
import json
import logging
import re
from time import monotonic as monotonic
from typing import Callable, Iterator, Literal, Protocol

from eva.application import action_timing as action_timing
from eva.application.request_measurement import request_series
from eva.application.guest_conversation import guest_turn
from eva.application.memory import PresenceMemory, RecallCurrentFacts
from eva.application.memory_audience import MemoryAudience
from eva.application.conversation_media import ConversationMediaContext
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.task_runtime import engine as _native
from eva.contracts.base import JsonValue
from eva.contracts.identity import IdentityPack

MEMORY_SEARCH_ACTION = "search_personal_memory"
DEFERRED_MEMORY_PROJECTION = "conversation-not-retrieved-v1"

_EAGER_PERSONAL_MEMORY_RE = re.compile(
    r"(?iu)\b("
    r"wat\s+weet\s+j(?:e|ij)|wat\s+herinner\s+j(?:e|ij)|weet\s+j(?:e|ij)\s+nog|herinner\s+j(?:e|ij)(?:\s+je)?|"
    r"ken\s+j(?:e|ij)\s+m(?:ij|e)|wie\s+ben\s+ik|"
    r"over\s+mij\b|van\s+mij\s+weet|mijn\s+(?:voorkeur(?:en)?|project(?:en)?|stijl|gewoonte(?:s|n)?|gezin|afspraken)|"
    r"waar\s+(?:waren|zijn)\s+we(?:\s+gebleven|\s+mee\s+bezig)?|"
    r"vorige\s+(?:keer|sessie|gesprek)|eerder\s+(?:besproken|gezegd|afgesproken|ingesteld)|"
    r"(?:gisteren|laatst|eerder)\s+hadden\s+we|(?:waarvoor|waarom|wat)\s+hadden\s+we|"
    r"openstaande?\s+(?:klus(?:sen)?|doel(?:en)?|vervolg)|vervolgklus(?:sen)?|"
    r"what\s+do\s+you\s+(?:know|remember)\s+about\s+me|do\s+you\s+remember|where\s+did\s+we\s+leave\s+off"
    r")"
)


def _needs_eager_personal_memory_recall(text: str) -> bool:
    """Return True when the turn explicitly asks about personal memory, preferences, or prior session continuity."""
    if not isinstance(text, str) or not text.strip():
        return False
    from eva.application.direct_contact import routing_text

    return bool(_EAGER_PERSONAL_MEMORY_RE.search(routing_text(text)))

_SILENT_COMPLETION_SUPPORTED = ContextVar("silent_completion_supported", default=False)


@contextmanager
def silent_completion_scope():
    """A trusted response adapter can render verified completion without speech."""
    token = _SILENT_COMPLETION_SUPPORTED.set(True)
    try:
        yield
    finally:
        _SILENT_COMPLETION_SUPPORTED.reset(token)

_INITIAL_MEMORY_TIMING_LOG = logging.getLogger(__name__ + ".initial_memory_timing")
_INITIAL_MEMORY_TIMING_LOG.setLevel(logging.INFO)
_INITIAL_MEMORY_TIMING_LOG.propagate = False
if not _INITIAL_MEMORY_TIMING_LOG.handlers:
    _INITIAL_MEMORY_TIMING_LOG.addHandler(logging.StreamHandler())


def _bounded_reply_text(text: str, maximum_words: int) -> str:
    """Keep the response contract usable without extending the model budget.

    A partial answer is explicit and ends at a paragraph or sentence boundary.
    Never splice a word, link or fenced code block. Authoritative action reply
    guards still run afterwards and retain their verified result references.
    """
    return _native().journal_bound(text, maximum_words)


class ConversationConflict(RuntimeError):
    """A replay reused a durable message identity for different content."""


class ConversationExecutionLimitReached(RuntimeError):
    """This turn exhausted its durable provider-request admission limit."""


class ConversationStopped(RuntimeError):
    """The principal durably requested no further steps for this turn."""


class ConversationClarificationRequired(RuntimeError):
    """A safe action needs one ordinary follow-up answer from the user."""

    def __init__(self, prompt: str) -> None:
        prompt = prompt.strip()
        if not prompt or len(prompt) > 240:
            raise ValueError("conversation clarification prompt is invalid")
        self.prompt = prompt
        super().__init__(prompt)


class ConversationReadAlreadyFailed(ConversationClarificationRequired):
    instruction = ("Dezelfde uitlezing is al mislukt. Kies een andere toegestane bron of corrigeer de invoer. "
                   "Herhaal deze uitlezing niet. Meld concreet wat ontbreekt als verdergaan niet kan.")


class ConversationActionInputRejected(ConversationClarificationRequired):
    """A tool input failed validation before admission or side effects."""

    def __init__(self, fields: tuple[str, ...], *, prompt: str =
                 "Deze stap is nog niet gestart. Controleer de gemarkeerde velden en corrigeer de invoer.") -> None:
        self.fields = fields
        super().__init__(prompt)


def _human_input_rejection_text(
    call: ConversationActionCall,
    fields: object,
    prompt: str,
    receipts: list[ConversationActionReceipt],
) -> str:
    from eva.application.action_rejection import human_rejection

    return human_rejection(call, fields, prompt, receipts)


_SHA256 = re.compile(r"[0-9a-f]{64}")
_TEXT_DELTA_SINK: ContextVar[Callable[[str], None] | None] = ContextVar(
    "eva_conversation_text_delta_sink", default=None
)

_TEXT_DELTA_PARTS: ContextVar[list[str] | None] = ContextVar(
    "eva_conversation_text_delta_parts", default=None
)


@contextmanager
def stream_conversation_text(sink: Callable[[str], None]) -> Iterator[None]:
    token = _TEXT_DELTA_SINK.set(sink)
    parts_token = _TEXT_DELTA_PARTS.set([])
    try:
        yield
    finally:
        _TEXT_DELTA_PARTS.reset(parts_token)
        _TEXT_DELTA_SINK.reset(token)


def publish_conversation_text(
    delta: str, *, tools_disabled: bool, final_answer: bool = False,
) -> None:
    """Publish a provisional answer, never an execution/completion receipt.

    Adapters may admit provider-marked final text even with tools available.
    Unmarked text keeps the existing tool-free requirement.
    """
    sink = _TEXT_DELTA_SINK.get()
    if sink is not None and (tools_disabled or final_answer) and delta:
        parts = _TEXT_DELTA_PARTS.get()
        if parts is not None:
            parts.append(delta)
        sink(delta)


def published_conversation_text_count() -> int:
    """Return the number of text deltas already emitted to the active stream sink."""
    parts = _TEXT_DELTA_PARTS.get()
    return len(parts) if parts is not None else 0


def publish_committed_conversation_text(text: str) -> None:
    """Offer a saved reply suffix without repeating provisional model text.

    The caller must validate the committed reply and current audience first.
    Diverging provisional text remains for the transport's final reconciliation.
    """
    parts = _TEXT_DELTA_PARTS.get()
    if parts is None:
        return
    prefix = "".join(parts)
    if text.startswith(prefix) and len(text) > len(prefix):
        publish_conversation_text(text[len(prefix):], tools_disabled=False, final_answer=True)


@dataclass(frozen=True, slots=True)
class ConversationModelUsage:
    """Provider-neutral usage, including honest partially measured retries."""

    measurement: Literal["measured", "partial", "unmeasured"]
    model_attempts: int | None
    tool_calls: int | None
    input_tokens: int | None
    output_tokens: int | None

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationModelUsage")

    @classmethod
    def measured(
        cls,
        *,
        model_attempts: int = 1,
        tool_calls: int,
        input_tokens: int,
        output_tokens: int,
    ) -> "ConversationModelUsage":
        return cls("measured", model_attempts, tool_calls, input_tokens, output_tokens)

    @classmethod
    def unmeasured(cls) -> "ConversationModelUsage":
        return cls("unmeasured", None, None, None, None)

    @classmethod
    def partial(
        cls,
        *,
        model_attempts: int,
        tool_calls: int,
        input_tokens: int,
        output_tokens: int,
    ) -> "ConversationModelUsage":
        """Keep known totals while admitting that some attempts lack usage."""

        return cls("partial", model_attempts, tool_calls, input_tokens, output_tokens)

    @classmethod
    def aggregate(
        cls, usages: tuple["ConversationModelUsage", ...]
    ) -> "ConversationModelUsage":
        return _native().journal_totals(cls, usages, False)

    def to_wire(self) -> dict[str, str | int | None]:
        return {
            "input_tokens": self.input_tokens,
            "measurement": self.measurement,
            "model_attempts": self.model_attempts,
            "output_tokens": self.output_tokens,
            "tool_calls": self.tool_calls,
        }

    @classmethod
    def from_wire(cls, value: object) -> "ConversationModelUsage":
        return _native().journal_wire(cls, value, False)


@dataclass(frozen=True, slots=True)
class ConversationModelTiming:
    """Measured provider time to first text and completed response, in ms."""

    first_content_ms: int | None
    completed_ms: int | None

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationModelTiming")

    @classmethod
    def unmeasured(cls) -> "ConversationModelTiming":
        return cls(None, None)

    @classmethod
    def aggregate(
        cls, timings: tuple["ConversationModelTiming", ...]
    ) -> "ConversationModelTiming":
        return _native().journal_totals(cls, timings, True)

    def to_wire(self) -> dict[str, int | None]:
        return {
            "completed_ms": self.completed_ms,
            "first_content_ms": self.first_content_ms,
        }

    @classmethod
    def from_wire(cls, value: object) -> "ConversationModelTiming":
        return _native().journal_wire(cls, value, True)


@dataclass(frozen=True, slots=True)
class ConversationObservationBinding:
    """Connector-attested media and subject region for one grounded correction."""

    observation_id: str
    media_sha256: str
    subject_region_sha256: str
    media_type: str
    source_ref: str

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationObservationBinding")

    @property
    def binding_sha256(self) -> str:
        encoded = json.dumps(
            {
                "media_sha256": self.media_sha256,
                "media_type": self.media_type,
                "observation_id": self.observation_id,
                "source_ref": self.source_ref,
                "subject_region_sha256": self.subject_region_sha256,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    @property
    def model_context(self) -> str:
        return (
            "Door de connector gebonden fotowaarneming: "
            f"observation_id={self.observation_id}; media_sha256={self.media_sha256}; "
            f"subject_region_sha256={self.subject_region_sha256}; "
            f"binding_sha256={self.binding_sha256}."
        )


@dataclass(frozen=True, slots=True)
class IdentityProfile:
    name: str
    description: str
    principles: tuple[str, ...]
    maximum_reply_words: int = 160
    identity_pack: IdentityPack | None = None

    def __post_init__(self) -> None:
        _native().journal_validate(self, "IdentityProfile")


@dataclass(frozen=True, slots=True)
class ConversationTurn:
    tenant_id: str
    installation_id: str
    principal_id: str
    conversation_id: str
    message_id: str
    text: str
    occurred_at: str
    audience: MemoryAudience
    project_id: str | None = None
    observation_binding: ConversationObservationBinding | None = None
    media_context: ConversationMediaContext | None = None
    media_context_sha256: str | None = None
    reply_context: ConversationReplyContext | None = None
    reply_context_sha256: str | None = None

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationTurn")

    @classmethod
    def private(
        cls,
        tenant_id: str,
        installation_id: str,
        principal_id: str,
        conversation_id: str,
        message_id: str,
        text: str,
        occurred_at: str,
        *,
        project_id: str | None = None,
        observation_binding: ConversationObservationBinding | None = None,
        media_context: ConversationMediaContext | None = None,
        media_context_sha256: str | None = None,
        reply_context: ConversationReplyContext | None = None,
        reply_context_sha256: str | None = None,
    ) -> "ConversationTurn":
        """Construct an explicitly private turn for non-group src/connectors/tests."""

        return cls(
            tenant_id=tenant_id,
            installation_id=installation_id,
            principal_id=principal_id,
            conversation_id=conversation_id,
            message_id=message_id,
            text=text,
            occurred_at=occurred_at,
            audience=MemoryAudience.private_person(principal_id=principal_id),
            project_id=project_id,
            observation_binding=observation_binding,
            media_context=media_context,
            media_context_sha256=media_context_sha256,
            reply_context=reply_context, reply_context_sha256=reply_context_sha256,
        )

    @property
    def grounded_text(self) -> str:
        if guest_turn(self):
            return self.text
        from eva.application.background_execution import independent_task
        task = independent_task(self)
        if task is not None:
            return task
        context = []
        if self.observation_binding is not None:
            context.append(self.observation_binding.model_context)
        if self.media_context is not None:
            context.append(self.media_context.model_context)
        if self.reply_context is not None:
            context.append(self.reply_context.model_context)
        return ("\n".join(context) + f"\nGebruikersbericht: {self.text}") if context else self.text


@dataclass(frozen=True, slots=True)
class GroundedReply:
    conversation_id: str
    message_id: str
    text: str
    evidence_memory_ids: tuple[str, ...]
    generated_at: str
    provider: str
    model_usage: ConversationModelUsage = field(
        default_factory=ConversationModelUsage.unmeasured
    )
    model_timing: ConversationModelTiming = field(
        default_factory=ConversationModelTiming.unmeasured
    )
    # text is a verified status fallback for older clients, not spoken dialogue.
    response_mode: Literal["reply", "silent"] = "reply"

    def __post_init__(self) -> None:
        _native().journal_validate(self, "GroundedReply")

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ConversationActionCall:
    call_id: str
    name: str
    arguments: dict[str, JsonValue]

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationActionCall")


@dataclass(frozen=True, slots=True)
class ConversationToolDescriptor:
    """Provider-owned model description for one externally executable tool."""

    name: str
    description: str
    input_schema: dict[str, JsonValue]
    completion_guidance: str = ""

    @classmethod
    def with_required_fields(cls, name: str, description: str,
                             properties: dict[str, dict[str, JsonValue]],
                             completion_guidance: str) -> ConversationToolDescriptor:
        return cls(name, description, {
            "additionalProperties": False, "properties": dict(properties),
            "required": list(properties), "type": "object",
        }, completion_guidance)

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationToolDescriptor")


@dataclass(frozen=True, slots=True)
class ConversationToolPreparation:
    """Provider-owned executable command plus safe receipt context."""

    tool_name: str
    arguments: dict[str, JsonValue]
    expected_proof: dict[str, JsonValue]
    receipt_output: dict[str, JsonValue]
    execution_timeout_seconds: int = 10
    verification_timeout_seconds: int = 10
    observation_output_key: str | None = None
    observation_tool_name: str | None = None
    observation_arguments: dict[str, JsonValue] | None = None
    tool_configuration_sha256: str | None = None

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationToolPreparation")


@dataclass(frozen=True, slots=True)
class ConversationActionReceipt:
    call: ConversationActionCall
    output: dict[str, JsonValue]
    # Host-only presentation; durable journals and completion use output.
    model_output: dict[str, JsonValue] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationActionReceipt")


def _first_action_receipt(call: ConversationActionCall, receipt: object) -> ConversationActionReceipt:
    """Bind the first result before model continuation, direct reply or publication.

    Adapters may canonicalize arguments. Only the durable, turn-scoped personal
    interest replay intentionally returns the original adoption's call ID.
    """
    return _native().journal_first(call, receipt)


@dataclass(frozen=True, slots=True)
class ConversationModelResult:
    text: str | None
    provider: str
    action_call: ConversationActionCall | None = None
    usage: ConversationModelUsage = field(
        default_factory=ConversationModelUsage.unmeasured
    )
    timing: ConversationModelTiming = field(
        default_factory=ConversationModelTiming.unmeasured
    )
    # Only completed, explicitly marked commentary validated by the adapter.
    # Ordinary text accompanying an action is never implicitly speakable.
    text_phase: Literal["commentary"] | None = None
    # The opening adapter offered explicit recall in the compact tool catalog.
    model_selected_memory: bool = False

    def __post_init__(self) -> None:
        _native().journal_validate(self, "ConversationModelResult")


@dataclass(frozen=True, slots=True)
class RecentConversationMessage:
    role: str
    text: str
    occurred_at: str
    playback_status: Literal["completed", "interrupted", "unconfirmed"] | None = None
    source_turn_sha256: str | None = None
    local_answer: bool = False
    # A committed answer to a private status question, never a work outcome or a room source.
    private_task_status: bool = False
    # A committed room lookup may also establish that a reading is unavailable.
    room_measurement: bool = False

    def __post_init__(self) -> None:
        _native().journal_validate(self, "RecentConversationMessage")


def _text_items(value: object) -> tuple[str, ...]:
    """Optional conversation hooks may return only the agreed sequence of strings."""
    if not isinstance(value, (tuple, list)) or not all(isinstance(item, str) for item in value):
        raise ConversationConflict("invalid conversation hook result")
    return tuple(value)


class ConversationMemoryPort(Protocol):
    def recall_for_presence(self, query: RecallCurrentFacts) -> PresenceMemory: ...


class ConversationModelPort(Protocol):
    def generate(
        self,
        turn: ConversationTurn,
        identity: IdentityProfile,
        memory: PresenceMemory,
        recent_messages: tuple[RecentConversationMessage, ...],
        *,
        available_actions: tuple[str, ...] = (),
        completed_action: ConversationActionReceipt | None = None,
        prior_actions: tuple[ConversationActionReceipt, ...] = (),
        self_context: tuple[str, ...] = (),
    ) -> ConversationModelResult: ...


class ConversationActionPort(Protocol):
    @property
    def action_names(self) -> tuple[str, ...]: ...

    def pending(self, turn: ConversationTurn) -> ConversationActionReceipt | None: ...

    def active_context(self, turn: ConversationTurn) -> tuple[str, ...]: ...

    def available_action_names(self, turn: ConversationTurn) -> tuple[str, ...]: ...

    def memory_query_hints(self, turn: ConversationTurn) -> tuple[str, ...]: ...

    def execute(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt: ...


class ConversationExternalToolPort(Protocol):
    """Provider-owned conversation tools routed without provider names in core."""

    @property
    def action_names(self) -> tuple[str, ...]: ...

    def pending(self, turn: ConversationTurn) -> ConversationActionReceipt | None: ...

    def execute(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationActionReceipt: ...


class ConversationExternalToolPlanner(Protocol):
    """Provider-side validation and translation for conversation tool calls."""

    @property
    def action_names(self) -> tuple[str, ...]: ...

    async def prepare(
        self, turn: ConversationTurn, call: ConversationActionCall
    ) -> ConversationToolPreparation: ...


class ConversationModelJournal(Protocol):
    """Durable model admissions and reported usage, independent of provider."""

    def begin_model_request(self, turn: ConversationTurn) -> str: ...

    def complete_model_request(
        self, turn: ConversationTurn, request_id: str, usage: ConversationModelUsage,
        *, outcome: str = "succeeded", local_stream_closed: bool | None = None,
    ) -> None: ...

    def model_usage(self, turn: ConversationTurn) -> ConversationModelUsage: ...


_MODEL_REQUEST_JOURNAL: ContextVar[tuple[ConversationTurn, ConversationModelJournal, str | None] | None] = ContextVar(
    "eva_model_request_journal", default=None,
)


@contextmanager
def observe_model_requests(
    turn: ConversationTurn, journal: ConversationModelJournal | None,
    *, style_mirror_sha256: str | None = None,
) -> Iterator[None]:
    if style_mirror_sha256 is not None and (not isinstance(style_mirror_sha256, str)
                                           or not _SHA256.fullmatch(style_mirror_sha256)):
        raise ValueError('model style mirror digest is invalid')
    token = _MODEL_REQUEST_JOURNAL.set(None if journal is None else (turn, journal, style_mirror_sha256))
    try:
        yield
    finally:
        _MODEL_REQUEST_JOURNAL.reset(token)


def begin_current_model_request() -> str | None:
    context = _MODEL_REQUEST_JOURNAL.get()
    if context is None:
        return None
    request_id = context[1].begin_model_request(context[0])
    _record_model_memory_context(context[0], context[1], request_id, context[2])
    return request_id


def _record_model_memory_context(turn, journal, request_id, digest):
    record = getattr(journal, 'record_model_memory_context', None)
    if digest is not None and callable(record):
        record(turn, request_id, style_mirror_sha256=digest)


def complete_current_model_request(
    request_id: str | None, usage: ConversationModelUsage, *, outcome: str = "succeeded",
    local_stream_closed: bool | None = None,
) -> None:
    context = _MODEL_REQUEST_JOURNAL.get()
    if context is not None and request_id is not None:
        if local_stream_closed is True:
            context[1].complete_model_request(context[0], request_id, usage,
                                             outcome=outcome, local_stream_closed=True)
        elif outcome == "succeeded":
            context[1].complete_model_request(context[0], request_id, usage)
        else:
            context[1].complete_model_request(context[0], request_id, usage, outcome=outcome)


class LivingConversation:
    """Recall memory on demand. Leave reflection to the background clock."""

    def __init__(
        self,
        memory: ConversationMemoryPort,
        model: ConversationModelPort,
        identity: IdentityProfile,
        actions: ConversationActionPort | None = None,
        *,
        before_step: Callable[[ConversationTurn, ConversationModelUsage], None] | None = None,
        contact_model: ConversationModelPort | None = None,
        outcome_advisor: Callable | None = None,
        history_search: Callable[[ConversationTurn, str], tuple[RecentConversationMessage, ...]] | None = None,
    ) -> None:
        self._memory, self._model = memory, model
        self._identity, self._actions = identity, actions
        self._before_step = before_step
        self._contact_model = contact_model
        self._history_search = history_search
        self._outcome_advisor = outcome_advisor or getattr(actions, "outcome_advisor", None)

    @request_series(conversation=True)
    def respond(
        self,
        turn: ConversationTurn,
        recent_messages: tuple[RecentConversationMessage, ...] = (),
        *,
        before_step: Callable[[ConversationTurn, ConversationModelUsage], None] | None = None,
        model_journal: ConversationModelJournal | None = None,
    ) -> GroundedReply:
        from eva.application.conversation_preparation import TurnPorts
        return TurnPorts(self, turn, recent_messages, before_step, model_journal).run()

    @staticmethod
    def _bound_observation_memory(
        turn: ConversationTurn, memory: PresenceMemory
    ) -> PresenceMemory:
        return _native().journal_memory(turn, memory)


__all__ = [
    "ConversationActionCall",
    "ConversationActionPort",
    "ConversationActionReceipt",
    "ConversationExternalToolPort",
    "ConversationExternalToolPlanner",
    "ConversationToolDescriptor",
    "ConversationToolPreparation",
    "ConversationClarificationRequired",
    "ConversationConflict",
    "ConversationObservationBinding",
    "ConversationTurn",
    "ConversationMemoryPort",
    "ConversationModelUsage",
    "ConversationModelPort",
    "ConversationModelResult",
    "GroundedReply",
    "IdentityProfile",
    "LivingConversation",
    "MEMORY_SEARCH_ACTION",
    "RecentConversationMessage",
    "publish_conversation_text",
    "stream_conversation_text",
]
