"""Channel-neutral conversation boundary for Eva's Living Core."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace as replace
from datetime import datetime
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
from eva.contracts.tool_deadlines import maximum_tool_execution_seconds
from eva.contracts.base import JsonValue, validate_json_value
from eva.contracts.canonical_json import canonical_sha256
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
    return bool(_EAGER_PERSONAL_MEMORY_RE.search(text))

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
    if len(text.split()) <= maximum_words:
        return text
    notice = "Dit antwoord is ingekort; de toelichting is onvolledig."
    available = maximum_words - len(notice.split())
    prefix = ""
    # Prefer complete paragraphs, retaining their original formatting and links.
    boundaries = [match.start() for match in re.finditer(r"\n\s*\n", text)]
    if not boundaries:
        boundaries = [match.start() for match in re.finditer(r"(?<=[.!?])\s+", text)]
    for end in boundaries:
        candidate = text[:end].rstrip()
        if len(candidate.split()) > available:
            break
        if candidate.count("```") % 2 or candidate.count("~~~") % 2:
            continue
        if candidate.count("[") != candidate.count("]") or candidate.count("(") != candidate.count(")"):
            continue
        prefix = candidate
    return notice if not prefix else notice + "\n\n" + prefix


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
_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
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
        values = (
            self.model_attempts,
            self.tool_calls,
            self.input_tokens,
            self.output_tokens,
        )
        if self.measurement == "unmeasured":
            if any(value is not None for value in values):
                raise ValueError("unmeasured model usage cannot carry values")
            return
        if self.measurement not in {"measured", "partial"} or any(
            value is None for value in values
        ):
            raise ValueError("measured model usage is incomplete")
        if any(
            not isinstance(value, int) or isinstance(value, bool) for value in values
        ):
            raise ValueError("measured model usage is invalid")
        attempts, tools, inputs, outputs = (int(value) for value in values if value is not None)
        if attempts < 0 or min(tools, inputs, outputs) < 0 or (
                attempts == 0 and (self.measurement != "measured" or any((tools, inputs, outputs)))):
            raise ValueError("measured model usage is invalid")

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
        if not usages or any(usage.measurement == "unmeasured" for usage in usages):
            return cls.unmeasured()
        model_attempts = sum(usage.model_attempts or 0 for usage in usages)
        tool_calls = sum(usage.tool_calls or 0 for usage in usages)
        input_tokens = sum(usage.input_tokens or 0 for usage in usages)
        output_tokens = sum(usage.output_tokens or 0 for usage in usages)
        if any(usage.measurement == "partial" for usage in usages):
            return cls.partial(
                model_attempts=model_attempts,
                tool_calls=tool_calls,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        return cls.measured(
            model_attempts=model_attempts,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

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
        fields = {
            "input_tokens",
            "measurement",
            "model_attempts",
            "output_tokens",
            "tool_calls",
        }
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError("model usage payload is invalid")
        measurement = value["measurement"]
        numeric = (
            value["model_attempts"],
            value["tool_calls"],
            value["input_tokens"],
            value["output_tokens"],
        )
        if measurement not in {"measured", "partial", "unmeasured"} or any(
            item is not None and (not isinstance(item, int) or isinstance(item, bool))
            for item in numeric
        ):
            raise ValueError("model usage payload is invalid")
        return cls(measurement, *numeric)  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class ConversationModelTiming:
    """Measured provider time to first text and completed response, in ms."""

    first_content_ms: int | None
    completed_ms: int | None

    def __post_init__(self) -> None:
        values = (self.first_content_ms, self.completed_ms)
        if any(
            value is not None and (type(value) is not int or value < 0)
            for value in values
        ):
            raise ValueError("model timing is invalid")
        if self.first_content_ms is not None and (
            self.completed_ms is None or self.first_content_ms > self.completed_ms
        ):
            raise ValueError("first content timing is invalid")

    @classmethod
    def unmeasured(cls) -> "ConversationModelTiming":
        return cls(None, None)

    @classmethod
    def aggregate(
        cls, timings: tuple["ConversationModelTiming", ...]
    ) -> "ConversationModelTiming":
        if not timings or any(item.completed_ms is None for item in timings):
            return cls.unmeasured()
        completed = sum(item.completed_ms or 0 for item in timings)
        final_first = timings[-1].first_content_ms
        first = (
            None
            if final_first is None
            else completed - (timings[-1].completed_ms or 0) + final_first
        )
        return cls(first, completed)

    def to_wire(self) -> dict[str, int | None]:
        return {
            "completed_ms": self.completed_ms,
            "first_content_ms": self.first_content_ms,
        }

    @classmethod
    def from_wire(cls, value: object) -> "ConversationModelTiming":
        if not isinstance(value, dict) or set(value) != {
            "completed_ms",
            "first_content_ms",
        }:
            raise ValueError("model timing payload is invalid")
        return cls(value["first_content_ms"], value["completed_ms"])  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class ConversationObservationBinding:
    """Connector-attested media and subject region for one grounded correction."""

    observation_id: str
    media_sha256: str
    subject_region_sha256: str
    media_type: str
    source_ref: str

    def __post_init__(self) -> None:
        if (
            not self.observation_id.strip()
            or len(self.observation_id) > 240
            or any(ord(character) < 32 for character in self.observation_id)
        ):
            raise ValueError("observation binding ID is invalid")
        if not _SHA256.fullmatch(self.media_sha256) or not _SHA256.fullmatch(
            self.subject_region_sha256
        ):
            raise ValueError("observation binding hash is invalid")
        if self.media_type not in {
            "image/heic",
            "image/jpeg",
            "image/png",
            "image/webp",
        }:
            raise ValueError("observation binding media type is invalid")
        if (
            not self.source_ref.strip()
            or len(self.source_ref) > 500
            or any(ord(character) < 32 for character in self.source_ref)
        ):
            raise ValueError("observation binding source is invalid")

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
        if not self.name.strip() or not self.description.strip():
            raise ValueError("identity name and description are required")
        if not self.principles or any(not item.strip() for item in self.principles):
            raise ValueError("identity requires non-empty principles")
        if not 20 <= self.maximum_reply_words <= 400:
            raise ValueError("identity reply limit must be between 20 and 400 words")
        if self.identity_pack is not None and (
            self.identity_pack.state != "current"
            or self.identity_pack.display_name != self.name
        ):
            raise ValueError("current IdentityPack does not match the active identity")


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
        if not all(
            (
                self.tenant_id,
                self.installation_id,
                self.principal_id,
                self.conversation_id,
                self.message_id,
            )
        ):
            raise ValueError("conversation turn identifiers are required")
        if not self.text.strip() or len(self.text.encode("utf-8")) > 65_536:
            raise ValueError("conversation turn text is empty or too large")
        if self.audience.principal_id != self.principal_id:
            raise ValueError("conversation turn audience principal differs")
        if self.media_context is not None and (
            self.audience.kind != "private_person"
            or self.media_context.source_ref != self.message_id
        ):
            raise ValueError("media context is not bound to this private turn")
        if self.media_context_sha256 is not None and (
            self.audience.kind != "private_person"
            or not isinstance(self.media_context_sha256, str)
            or _SHA256.fullmatch(self.media_context_sha256) is None
            or (self.media_context is not None
                and self.media_context.context_sha256 != self.media_context_sha256)
        ):
            raise ValueError("media context digest is invalid")
        if self.reply_context is not None and (
                not isinstance(self.reply_context, ConversationReplyContext)
                or self.audience.kind != "private_person"
                or not self.reply_context.source_ref.startswith(self.conversation_id + ":")
                or self.reply_context.source_ref == self.message_id
                or self.reply_context.occurred_at > self.occurred_at):
            raise ValueError("reply context is not bound to this private conversation")
        if self.reply_context_sha256 is not None and (
                self.audience.kind != "private_person"
                or not isinstance(self.reply_context_sha256, str)
                or _SHA256.fullmatch(self.reply_context_sha256) is None
                or (self.reply_context is not None
                    and self.reply_context.context_sha256 != self.reply_context_sha256)):
            raise ValueError("reply context digest is invalid")
        if self.audience.kind == "household":
            prefix = f"household:{self.audience.household_id}:conversation:"
            if (not self.conversation_id.startswith(prefix)
                    or not self.conversation_id.removeprefix(prefix)
                    or not self.message_id.startswith(self.conversation_id + ":")
                    or self.project_id is not None or self.observation_binding is not None):
                raise ValueError("household turn is not bound to its audience")
        if self.audience.kind == "telegram_group":
            assert self.audience.group_chat_id is not None
            prefix = f"telegram:{self.audience.group_chat_id}:"
            if (
                self.conversation_id != f"telegram:{self.audience.group_chat_id}"
                or not self.message_id.startswith(prefix)
                or self.project_id is not None
                or self.observation_binding is not None
            ):
                raise ValueError("Telegram group turn is not bound to its audience")
        if self.project_id is not None and (
            not self.project_id.strip() or len(self.project_id) > 200
        ):
            raise ValueError("conversation turn project ID is invalid")
        try:
            datetime.strptime(self.occurred_at, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as error:
            raise ValueError(
                "conversation turn timestamp must be canonical UTC"
            ) from error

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
        if not isinstance(self.response_mode, str) or self.response_mode not in {"reply", "silent"}:
            raise ValueError("grounded reply response mode is invalid")
        if not isinstance(self.model_usage, ConversationModelUsage):
            raise ValueError("grounded reply model usage is invalid")
        if not isinstance(self.model_timing, ConversationModelTiming):
            raise ValueError("grounded reply model timing is invalid")

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ConversationActionCall:
    call_id: str
    name: str
    arguments: dict[str, JsonValue]

    def __post_init__(self) -> None:
        if not self.call_id.strip() or len(self.call_id) > 240:
            raise ValueError("conversation action call ID is invalid")
        if not self.name.strip() or len(self.name) > 120:
            raise ValueError("conversation action name is invalid")
        validate_json_value(self.arguments)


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
        if _TOOL_NAME.fullmatch(self.name) is None:
            raise ValueError("conversation tool name is invalid")
        if (
            not self.description.strip()
            or len(self.description.encode("utf-8")) > 4_096
        ):
            raise ValueError("conversation tool description is invalid")
        if len(self.completion_guidance.encode("utf-8")) > 4_096:
            raise ValueError("conversation tool completion guidance is invalid")
        validate_json_value(self.input_schema)
        required = self.input_schema.get("required")
        if (
            self.input_schema.get("type") != "object"
            or self.input_schema.get("additionalProperties") is not False
            or not isinstance(self.input_schema.get("properties"), dict)
            or not isinstance(required, list)
            or any(not isinstance(value, str) for value in required)
            or len(json.dumps(self.input_schema, ensure_ascii=False).encode("utf-8"))
            > 16_384
        ):
            raise ValueError("conversation tool input schema is invalid")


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
        if not self.tool_name.strip() or len(self.tool_name) > 240:
            raise ValueError("prepared conversation tool name is invalid")
        validate_json_value(self.arguments)
        validate_json_value(self.expected_proof)
        validate_json_value(self.receipt_output)
        if (self.observation_tool_name is None) != (self.observation_arguments is None):
            raise ValueError("prepared conversation observation command is incomplete")
        if self.observation_tool_name is not None and (
            not self.observation_tool_name.strip()
            or len(self.observation_tool_name) > 240
        ):
            raise ValueError("prepared conversation observation tool is invalid")
        if self.observation_arguments is not None:
            validate_json_value(self.observation_arguments)
        if self.tool_configuration_sha256 is not None and (
            len(self.tool_configuration_sha256) != 64
            or any(
                character not in "0123456789abcdef"
                for character in self.tool_configuration_sha256
            )
        ):
            raise ValueError("prepared conversation tool configuration is invalid")
        if set(self.receipt_output) & {"contract", "durable", "proof", "status"}:
            raise ValueError("prepared conversation receipt uses reserved fields")
        maximum_execution_seconds = maximum_tool_execution_seconds(self.tool_name)
        if not 1 <= self.execution_timeout_seconds <= maximum_execution_seconds:
            raise ValueError("prepared conversation execution timeout is invalid")
        if not 1 <= self.verification_timeout_seconds <= 60:
            raise ValueError("prepared conversation verification timeout is invalid")
        if self.observation_output_key is not None and (
            not self.observation_output_key.isidentifier()
            or len(self.observation_output_key) > 80
            or self.observation_output_key in self.receipt_output
            or self.observation_output_key in {"contract", "durable", "proof", "status"}
        ):
            raise ValueError("prepared conversation observation output is invalid")


@dataclass(frozen=True, slots=True)
class ConversationActionReceipt:
    call: ConversationActionCall
    output: dict[str, JsonValue]
    # Host-only presentation; durable journals and completion use output.
    model_output: dict[str, JsonValue] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        validate_json_value(self.output)
        if self.model_output is not None:
            validate_json_value(self.model_output)


def _first_action_receipt(call: ConversationActionCall, receipt: object) -> ConversationActionReceipt:
    """Bind the first result before model continuation, direct reply or publication.

    Adapters may canonicalize arguments. Only the durable, turn-scoped personal
    interest replay intentionally returns the original adoption's call ID.
    """
    if isinstance(receipt, ConversationActionReceipt) and receipt.call.name == call.name:
        if receipt.call.call_id == call.call_id:
            if receipt.call is call:
                return receipt
            # The journal strips whitespace only from these specific fields.
            # Preserve file contents, arbitrary tool arguments and JSON types.
            expected = dict(call.arguments)
            fields = {
                "adopt_personal_interest": ("title", "motivation", "next_exploration"),
                "record_observation_identity_correction": ("corrected_name",),
                "research_current_options": ("question", "title", "options"),
                "checkpoint_document_task": ("title",),
            }
            for key in fields.get(call.name, ()):
                value = expected.get(key)
                if isinstance(value, str):
                    expected[key] = value.strip()
                elif key == "options" and isinstance(value, list):
                    expected[key] = [v.strip() if isinstance(v, str) else v for v in value]
            if canonical_sha256(receipt.call.arguments) in (
                canonical_sha256(call.arguments), canonical_sha256(expected)
            ):
                return receipt
        out = receipt.output
        if (call.name == "adopt_personal_interest"
                and out.get("contract") == "EvaConversationActionReceipt/v1"
                and out.get("durable") is True and out.get("disposition") == "already_adopted"
                and out.get("state") == "active" and isinstance(out.get("intent_id"), str)
                and out["intent_id"]):
            return receipt
    raise ConversationConflict("conversation action returned another call")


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

    def __post_init__(self) -> None:
        if self.text is not None and not self.text.strip():
            raise ValueError("conversation model text cannot be blank")
        if not self.provider.strip():
            raise ValueError("conversation model provider is required")
        if self.text is None and self.action_call is None:
            raise ValueError("conversation model returned neither text nor action")
        if not isinstance(self.usage, ConversationModelUsage):
            raise ValueError("conversation model usage is invalid")
        if not isinstance(self.timing, ConversationModelTiming):
            raise ValueError("conversation model timing is invalid")
        if self.text_phase not in (None, "commentary") or (
            self.text_phase == "commentary"
            and (self.text is None or self.action_call is None)
        ):
            raise ValueError("conversation model text phase is invalid")


@dataclass(frozen=True, slots=True)
class RecentConversationMessage:
    role: str
    text: str
    occurred_at: str
    playback_status: Literal["completed", "interrupted", "unconfirmed"] | None = None
    source_turn_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.source_turn_sha256 is not None and (
                not isinstance(self.source_turn_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", self.source_turn_sha256) is None):
            raise ValueError("recent conversation source turn is invalid")
        if self.playback_status not in (None, "completed", "interrupted", "unconfirmed"):
            raise ValueError("recent conversation playback status is invalid")
        if not self.role.strip() or len(self.role) > 64:
            raise ValueError("recent conversation role is invalid")
        if not self.text.strip() or len(self.text.encode("utf-8")) > 65_536:
            raise ValueError("recent conversation text is invalid")
        try:
            datetime.strptime(self.occurred_at, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as error:
            raise ValueError(
                "recent conversation timestamp must be canonical UTC"
            ) from error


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
        expected = (
            None
            if turn.observation_binding is None
            else f"observation-binding:{turn.observation_binding.binding_sha256}"
        )
        kept_facts = tuple(
            fact
            for fact in memory.confirmed_facts
            if not fact.evidence_ref.startswith("observation-binding:")
            or fact.evidence_ref == expected
        )
        if kept_facts == memory.confirmed_facts:
            return memory
        kept_ids = {fact.fact_id for fact in kept_facts}
        kept_selected = []
        excluded = dict(memory.recall.excluded_reasons)
        for item in memory.recall.selected:
            if item.fact_id in kept_ids:
                kept_selected.append(
                    item.model_copy(update={"rank": len(kept_selected) + 1})
                )
            else:
                excluded[item.fact_id] = "observation_binding_mismatch"
        return PresenceMemory(
            memory.recall.model_copy(
                update={
                    "excluded_reasons": excluded,
                    "selected": kept_selected,
                }
            ),
            kept_facts,
            memory.style_mirror,
        )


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
