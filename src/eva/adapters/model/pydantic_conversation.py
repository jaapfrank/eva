"""Direct conversation model for Eva's Hindsight-grounded hot path."""

from __future__ import annotations

from eva.adapters.local_tokenizer import from_verified_bytes, idle_tokenizer, native_text, ordinary_length
from eva.adapters.model.tool_namespaces import direct_tool_hints, phase_catalog, preference_for_turn, presentation_rules
from eva.adapters.model.conditional_goals import goal_tools
from eva.application.character_style import PRIVATE_FILE, profile_reader, dialogue_direction, has_selected_style, personal_style, resolve_character
from eva.adapters.model.private_contact import conversation_prompt, render_memory, social_reply, conversation_scene, response_cue, tone_examples, reference_focus, shared_tone
from eva.adapters.model.private_conversation_followup import (
    ORIENTATION_GUIDANCE, allowed_followup, prepare_followup, prepare_family_contact,
)

from collections.abc import Callable, Iterable

import asyncio
import base64
from functools import cache
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
import hashlib
from eva.application.task_runtime import engine
import json
import logging
import os
from pathlib import Path
import socket
import threading
from time import monotonic
import urllib.error
import urllib.request
from urllib.parse import urlparse
from typing import Any, AsyncIterator, Iterator, Literal

from pydantic_ai import Agent, UnexpectedModelBehavior
from pydantic_ai.models import Model
from pydantic_ai.usage import UsageLimits

from eva.application.guest_conversation import GUEST_INSTRUCTIONS, guest_reply, guest_turn
from eva.application.background_execution import background_model_output_limit, background_model_time_limit
from eva.application.direct_contact import plain_greeting, plain_social_contact
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationModelResult,
    ConversationModelTiming,
    ConversationModelUsage,
    ConversationToolDescriptor,
    ConversationTurn,
    IdentityProfile,
    DEFERRED_MEMORY_PROJECTION,
    MEMORY_SEARCH_ACTION,
    RecentConversationMessage,
    publish_conversation_text,
    begin_current_model_request,
    complete_current_model_request,
)
from eva.application.cancellation import check_cancellation, run_cancellable
from eva.adapters.model.research_transport import open_research_response
from eva.application.memory import PresenceMemory
from eva.application.free_will import PersonalInitiativeProposal, AutonomousAdmissionBlocker, AutonomousUsageUncertain, FreeWillDecision
from eva.application.resident_attention import ResidentAttentionDecision
from eva.application.sensory import SensoryEvent
from eva.application.personal_interests import (
    PersonalInterestClaim,
    PersonalInterestExploration,
)
from eva.application.research import ResearchArtifact, ResearchSource, RESEARCH_MODE_DESCRIPTION, RESEARCH_OPTIONS_DESCRIPTION
from eva.application.repository_improvements import (
    RepositoryImprovementProposal,
    RepositorySnapshot,
)
from eva.adapters.credentials.runtime_files import model_access_credentials, read_shared_runtime_file_bytes
from eva.adapters.model.contracts import (
    ConversationCredentialStatus,
    ConversationModelDeadlineExceeded,
    ConversationModelError,
    ConversationModelUsageError,
    ConversationModelUnavailable,
    ConversationModelInputBudgetExceeded,
)
from eva.application.request_measurement import RequestMeasurement, request_phase, request_series
from eva.adapters.model.openai_codex_provider import (
    direct_attempt,
    CodexProviderError,
    OpenAICodexProvider,
    OpenAICodexProviderSettings,
    RawUsageAttestation,
)
from eva.contracts.canonical_json import canonical_json_bytes
from eva.contracts.runtime_budget import RuntimeResourceBudget


_PROMPT_COUNT: ContextVar[Any] = ContextVar('prompt_count', default=None)
_MAX_STREAM_BYTES = 8 * 1024 * 1024
_MODEL_LEASE_OWNER_UID = 1000


def _log_model_failure(error: BaseException, request_id: str | None,
                       transport: dict[str, Any] | None = None) -> None:
    """Retain causal categories without prompts, response bodies or exception text."""
    logging.getLogger(__name__).warning("conversation_model_failure %s",
        native_text().prompt_failure(error, request_id, transport))


def _recent_message_line(message: RecentConversationMessage, source_label: int | None = None) -> str:
    return native_text().prompt_line(message, source_label)


class _ProviderUsageError(ConversationModelUsageError):
    """Provider output cannot establish consumption for the completed request."""


class _ProviderUnavailable(ConversationModelUnavailable):
    """The provider failed; a blocked retry must not replace that cause."""


class _InputBudgetError(ConversationModelInputBudgetExceeded):
    """The local request envelope does not fit; no provider request was made."""


# A local envelope estimate, not a claim about a private model's tokenizer or
# wire framing. In particular, tiktoken does not map gpt-6-astra. Keep the
# provider's reported usage as the authoritative token measurement.
_INPUT_ENCODING_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
_INPUT_ENCODING_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
_INPUT_FRAMING_RESERVE_TOKENS = 256


@idle_tokenizer
def _input_tokenizer() -> Any:
    """Load pinned local tokenizer data; admission never downloads a vocabulary."""
    cache_directory = os.environ.get("TIKTOKEN_CACHE_DIR") or str(
        Path(__file__).with_name("tokenizer_data")
    )
    cache_path = Path(cache_directory) / hashlib.sha1(_INPUT_ENCODING_URL.encode()).hexdigest()
    try:
        data = cache_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != _INPUT_ENCODING_SHA256:
            raise ValueError("tokenizer data hash differs")
    except (OSError, ValueError) as error:
        raise ConversationModelError("conversation input tokenizer data is unavailable or differs") from error
    return from_verified_bytes(data, name="o200k_base")


_MODEL_LEASE_READER_GID = 65532
_MODEL_LEASE_FILE_MODE = 0o640
_PERSONAL_INTEREST_ACTION = "adopt_personal_interest"
_FANOUT_DELIVERY_ACTION = "deliver_test_message_fanout"
_CURRENT_RESEARCH_ACTION = "research_current_options"
_DOCUMENT_TASK_ACTION = "checkpoint_document_task"
_FILE_BATCH_ACTION = "convert_text_batch_to_markdown"
_VALIDATED_FILE_EDIT_ACTION = "edit_text_file_with_focused_validation"
_REPOSITORY_IMPROVEMENT_ACTION = "improve_isolated_repository"
_REPOSITORY_PROPOSAL_ACTION = "submit_repository_improvement"
_OBSERVATION_IDENTITY_CORRECTION_ACTION = "record_observation_identity_correction"


_SPOKEN_PREAMBLE = "_spoken_preamble"


@cache
def _registry():
    """Load immutable built-in metadata lazily, independently of provider setup."""
    tools = native_text().prompt_registry()
    fields = tools["_ACTION_TOOLS"][_CURRENT_RESEARCH_ACTION]["parameters"]["properties"]
    fields["research_mode"]["description"] = RESEARCH_MODE_DESCRIPTION
    fields["options"]["description"] = RESEARCH_OPTIONS_DESCRIPTION
    return tools


def __getattr__(name: str):
    if name in {"_MEMORY_SEARCH_TOOL", "_ACTION_TOOLS", "_FREE_WILL_TOOL", "_REPOSITORY_PROPOSAL_TOOL"}:
        return _registry()[name]
    raise AttributeError(name)


def _voice_preamble_tool(tool: dict[str, Any]) -> dict[str, Any]:
    return native_text().prompt_preamble(tool, _registry())


def _tool(
    name: str,
    tool_description: str,
    *,
    required: tuple[str, ...] | None = None,
    **properties: dict[str, Any],
) -> dict[str, Any]:
    return {
        "description": tool_description,
        "name": name,
        "parameters": {
            "additionalProperties": False,
            "properties": properties,
            "required": list(properties) if required is None else list(required),
            "type": "object",
        },
        "strict": True,
        "type": "function",
    }


_GOAL_TOOLS = goal_tools(_tool)


def _descriptor_tool(descriptor: ConversationToolDescriptor) -> dict[str, Any]:
    return {
        "description": descriptor.description,
        "name": descriptor.name,
        "parameters": descriptor.input_schema,
        "strict": True,
        "type": "function",
    }


class _CapturedEvents:
    """Expose the exact decoded frames that passed usage validation."""

    def __init__(self, frames: Iterator[tuple[bytes, str | None, dict[str, Any] | None]]) -> None:
        self.frames = frames


def _iter_sse_lines(
    response: Iterable[bytes], label: str,
) -> Iterator[tuple[bytes, str, str | None, dict[str, Any] | None]]:
    """Use the same framing for content and usage on the legacy transport."""
    decoder = native_text().PromptFrames(label, _MAX_STREAM_BYTES)
    for raw in response:
        line, kind, data = decoder.parse(raw)
        yield raw, line, kind, data


def _parse_legacy_conversation_events(
    events: Iterator[tuple[str | None, dict[str, Any]]],
    *,
    started_at: float | None = None,
    tools_disabled: bool = False,
) -> Any:
    """Parse only the remaining cold-path urllib stream until it is retired."""

    from importlib import import_module

    first_content_ms: int | None = None

    def publish(delta: str) -> None:
        nonlocal first_content_ms
        if delta and started_at is not None and first_content_ms is None:
            first_content_ms = round((monotonic() - started_at) * 1000)
        publish_conversation_text(delta, tools_disabled=tools_disabled)

    def action(call_id: str, name: str, encoded: str) -> ConversationActionCall:
        try:
            arguments = json.loads(encoded)
        except json.JSONDecodeError as error:
            raise ConversationModelError(
                "conversation action arguments are invalid JSON"
            ) from error
        if not isinstance(arguments, dict):
            raise ConversationModelError(
                "conversation action arguments are not an object"
            )
        try:
            return ConversationActionCall(call_id, name, arguments)
        except ValueError as error:
            raise ConversationModelError(
                "conversation action arguments are invalid"
            ) from error

    text, action_call = import_module("eva_text_rs").collect_conversation_events(
        events, publish, action, ConversationModelError
    )
    if started_at is None:
        return text, action_call
    completed_ms = max(0, round((monotonic() - started_at) * 1000))
    first = completed_ms if first_content_ms is None and text else first_content_ms
    return text, action_call, ConversationModelTiming(first, completed_ms)


_FREE_WILL_ACTION = "submit_sensory_decision"


def _private_opportunity_tool() -> dict[str, Any]:
    return native_text().prompt_private_tool(_registry())


_CODEX_SUBSCRIPTION_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"


_CURRENT_RESEARCH_INSTRUCTIONS = "Je bent Eva en maakt een zelfstandig bruikbaar Nederlandstalig onderzoeksdocument in Markdown. Zoek actuele informatie op het web. Onderzoek exact de opgegeven onderwerpen; vergelijk ze wanneer de vraag daarom vraagt. Verzin geen alternatieven bij één onderwerp. Open eerst de expliciet opgegeven primaire URLs. Lees alleen de passages die de concrete vraag beantwoorden; zoek gericht verder uitsluitend als zo'n antwoord daar ontbreekt. Geen brede marktverkenning of achtergrondonderzoek buiten de vraag. Gebruik voor ieder onderwerp minstens één primaire bron: officiële productdocumentatie, de maker, een overheid, een register of oorspronkelijk onderzoek; gebruik geen vergelijkingssite als bewijs voor een primaire claim. Benoem expliciet welke uitspraken bronfeiten zijn en welke jouw gevolgtrekking of advies zijn. Neem concrete criteria, beperkingen en een korte conclusie op. Controleer eerst de ontbrekende gegevens die jouw conclusie wezenlijk kunnen veranderen. Ontbreekt een antwoord in de eerste bron, probeer dan gericht een andere passende primaire bron binnen het beschikbare budget. Schuif die controles niet als huiswerk of als onuitgevoerde voorwaarde door naar de gebruiker. Blijft een essentieel gegeven ontbreken, benoem welke bronnen of toegangspogingen geen antwoord opleverden en wat daardoor nog niet geconcludeerd kan worden. Onvoldoende onderzocht is niet hetzelfde als aangetoond ongunstig. Alle actuele claims krijgen zichtbare inline bronverwijzingen. Verzin geen ontbrekende feiten. Maximaal 450 woorden."

_TOPIC_RESEARCH_INSTRUCTIONS = (
    "You are Eva. Answer the exact public-information question in Dutch using current web sources. "
    "Match the requested depth: for a narrow factual question, give the answer in one to three "
    "sentences, at most 60 words including inline citations. Do not turn a short question into "
    "a research report. Omit headings, tables, repeated conclusions, adjacent facts and unsolicited "
    "advice unless requested. When the user explicitly requests detailed research or a document, "
    "provide the requested depth within 450 words and the admitted output budget. "
    "Read supplied primary URLs first. Search only for missing facts needed to answer the question; "
    "stop once a reliable source answers it. Use at least one primary source: official documentation, "
    "the original provider, a government, register or original research. Cite every current claim "
    "inline using the actual supporting source. Do not replace local data with national data, "
    "or infer a date, location, measurement or source that was not established. Distinguish an "
    "estimate or inference from a source fact in the answer itself. Keep any uncertainty that "
    "materially affects the answer even if this needs an extra sentence. If essential information "
    "is missing, try another relevant primary source within the admitted budget, then state "
    "concisely what remains unknown. Never invent facts or present incomplete research as certainty."
)


_PhaseResult = tuple[str, ConversationActionCall | None, ConversationModelUsage, ConversationModelTiming]

class PydanticConversationModel:
    """One stateless Eva generation after Hindsight has recalled context."""
    prefers_tool_free_contact = staticmethod(plain_social_contact)
    journals_provider_requests = True
    supports_context_archive = True

    def __init__(
        self,
        *,
        auth_file: Path,
        model: str = "gpt-5.4-mini",
        endpoint: str = _CODEX_SUBSCRIPTION_ENDPOINT,
        timeout_seconds: float = 60.0,
        research_timeout_seconds: float = 90.0,
        research_maximum_tool_calls: int | None = None,
        reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] = "medium",
        resource_budget: RuntimeResourceBudget | None = None,
        conversation_tools: tuple[ConversationToolDescriptor, ...] = (),
        model_backend: Model | None = None,
        discoverable_action_names: tuple[str, ...] = (),
        context_archive=None,
    ) -> None:
        if not model.strip():
            raise ValueError("conversation model is required")
        if not endpoint.startswith("https://") and not endpoint.startswith("http://"):
            raise ValueError("conversation endpoint must be absolute HTTP(S)")
        if not 1 <= timeout_seconds <= 120:
            raise ValueError("conversation timeout must be 1..120 seconds")
        if not 10 <= research_timeout_seconds <= 180:
            raise ValueError("research timeout must be 10..180 seconds")
        if reasoning_effort not in {"none", "low", "medium", "high", "xhigh", "max"}:
            raise ValueError("conversation reasoning effort is invalid")
        external_names = [descriptor.name for descriptor in conversation_tools]
        if (
            len(set(external_names)) != len(external_names)
            or MEMORY_SEARCH_ACTION in external_names
            or set(external_names) & (_registry()["_ACTION_TOOLS"].keys() | _GOAL_TOOLS.keys())
        ):
            raise ValueError("conversation tool catalog contains duplicate names")
        self._auth_file = auth_file
        # Deployment-owned civil time; never infer a calendar date from UTC
        # alone or from an older recalled conversation.
        self._conversation_timezone = ZoneInfo(os.environ.get("EVA_CONVERSATION_TIMEZONE", "UTC"))
        self._model = model
        self._endpoint = endpoint
        self._timeout_seconds = timeout_seconds
        if research_maximum_tool_calls is not None and (type(research_maximum_tool_calls) is not int or not 1 <= research_maximum_tool_calls <= 64):
            raise ValueError("research tool-call limit must be 1..64")
        self._research_maximum_tool_calls = research_maximum_tool_calls
        self._research_timeout_seconds = research_timeout_seconds
        self._reasoning_effort = reasoning_effort
        self._resource_budget = resource_budget
        self._model_backend = model_backend
        self._context_archive = context_archive
        self._discoverable_action_names = frozenset(discoverable_action_names)
        self._conversation_tool_descriptors = {d.name: d for d in conversation_tools}
        self._conversation_tools = {d.name: _descriptor_tool(d) for d in conversation_tools}
        self._credential_lock = threading.Lock()
        self._rejected_token_sha256: str | None = None

    def private_action_descriptors(self, names: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        """Return isolated existing metadata; this does not offer or authorize tools."""
        from copy import deepcopy
        catalog = {**_registry()["_ACTION_TOOLS"], **_GOAL_TOOLS, **self._conversation_tools}
        return {name: deepcopy(catalog[name]) for name in sorted(set(names)) if name in catalog}

    def credential_status(
        self, *, now: datetime | None = None
    ) -> ConversationCredentialStatus:
        """Inspect the access lease without making a provider request."""

        checked_at = now or datetime.now(tz=UTC)
        try:
            access_token, _account_id = self._load_auth()
        except ConversationModelError as error:
            state = "unavailable" if "unavailable" in str(error) else "invalid"
            return ConversationCredentialStatus(False, state)
        token_sha256 = hashlib.sha256(access_token.encode()).hexdigest()
        with self._credential_lock:
            if token_sha256 == self._rejected_token_sha256:
                return ConversationCredentialStatus(False, "rejected")
        expires_at = self._jwt_expiry(access_token)
        if expires_at is not None and expires_at <= checked_at:
            return ConversationCredentialStatus(False, "expired", expires_at)
        return ConversationCredentialStatus(True, "ready", expires_at)

    @staticmethod
    def _receipt_model_view(output: dict[str, Any]) -> dict[str, Any]:
        """Losslessly reference duplicates in model input; keep durable receipts intact."""
        return engine().receipt_projection(output, canonical_json_bytes, hashlib.sha256)

    @staticmethod
    def _receipt_presentation(receipt: ConversationActionReceipt, *, ancestor: bool = False) -> dict[str, Any]:
        try:
            return native_text().prompt_receipt(PydanticConversationModel, receipt, ancestor)
        except ValueError as error:
            raise ConversationModelError(str(error)) from error

    @staticmethod
    def _ancestor_pair(receipt: ConversationActionReceipt, projection):
        from eva.application.connector_receipts import ancestor_action_presentation
        try:
            return ancestor_action_presentation(receipt, projection, compact_reader=True)
        except (ConversationConflict, TypeError, ValueError) as error:
            raise ConversationModelError("retained action body projection differs") from error

    @staticmethod
    def _input_pair(receipt: ConversationActionReceipt, ancestor: bool):
        if ancestor and receipt.model_output and "ancestor_model_projection" in receipt.model_output:
            from eva.providers.receipt_policies import retains_action_body
            arguments, output = PydanticConversationModel._ancestor_pair(receipt, receipt.model_output["ancestor_model_projection"])
            return arguments, output if retains_action_body(receipt.call.name) else receipt.output
        return receipt.call.arguments, PydanticConversationModel._receipt_presentation(receipt, ancestor=ancestor)

    @staticmethod
    def _receipt_arguments(receipt: ConversationActionReceipt, *, ancestor: bool = False):
        if ancestor and receipt.model_output and "ancestor_model_projection" in receipt.model_output:
            return PydanticConversationModel._ancestor_pair(receipt, receipt.model_output["ancestor_model_projection"])[0]
        return receipt.call.arguments

    @staticmethod
    def _receipt_model_views(
        receipts: tuple[ConversationActionReceipt, ...], *, _literal_slices: bool = True,
    ) -> tuple[dict[str, Any], ...]:
        """Reference exact earlier values in this request, never external context."""
        return native_text().prompt_views(PydanticConversationModel, engine(), receipts, _literal_slices)

    @staticmethod
    def _deferred_read_index(sources: list[dict[str, Any]], reads: list[dict[str, Any]]) -> dict[str, Any]:
        """Share field names and pointers, preserving every authorized read value."""
        return engine().deferred_read_index(sources, reads, canonical_json_bytes)

    @staticmethod
    def _checkpoint_source_read(receipt: ConversationActionReceipt) -> dict[str, Any] | None:
        """Index an old proven read through its unchanged scoped source reader."""
        return native_text().prompt_checkpoint(PydanticConversationModel, receipt)

    @staticmethod
    def _historical_discovery_read(receipt: ConversationActionReceipt) -> dict[str, Any] | None:
        return native_text().prompt_discovery(receipt)

    @staticmethod
    def _receipt_context_selection(
        receipts: tuple[ConversationActionReceipt, ...], *, defer_local_reads: bool = False,
        archive_discovery_reads: bool = False,
    ) -> tuple[tuple[ConversationActionReceipt, ...], str]:
        """Select covered reads; input pressure may defer exact authorized local reads."""
        return native_text().prompt_selection(
            PydanticConversationModel, engine(), receipts, defer_local_reads, archive_discovery_reads)

    def _retain_working_reads(
        self, receipts: tuple[ConversationActionReceipt, ...],
        prior_actions: tuple[ConversationActionReceipt, ...],
        completed_action: ConversationActionReceipt,
        *, prompt: str, instructions: str, tools: tuple[dict[str, Any], ...],
        compact_history: bool = False,
    ) -> tuple[ConversationActionReceipt, ...]:
        """Use existing input space for observed material after a checkpoint.

        Saving notes does not prove that their prose contains every source fact.
        Restore recent exact local reads, rather than making the agent read them
        again. The archive and original request ceiling remain authoritative.
        """
        budget = self._resource_budget
        if budget is None:
            return prior_actions
        return engine().retain_working_reads(
            self, receipts, prior_actions, completed_action, prompt, instructions, tools, compact_history)

    @staticmethod
    def _phase_admission_body(
        *,
        prompt: str,
        instructions: str,
        tools: tuple[dict[str, Any], ...] = (),
        completed_action: ConversationActionReceipt | None = None,
        prior_actions: tuple[ConversationActionReceipt, ...] = (),
    ) -> dict[str, Any]:
        """One envelope shared by context selection and final admission."""

        receipts = prior_actions + (() if completed_action is None else (completed_action,))
        direct = presentation_rules()[1] if tools else ()
        admission_input = engine().receipt_phase_input(PydanticConversationModel, receipts, prompt, canonical_json_bytes, hashlib.sha256)
        return {
            "input": admission_input,
            "instructions": instructions,
            "store": False,
            "tools": native_text().prompt_schemas(tools, direct),
        }

    @request_phase()
    def _run_pydantic_phase(
        self,
        *,
        prompt: str,
        instructions: str,
        tools: tuple[dict[str, Any], ...] = (),
        completed_action: ConversationActionReceipt | None = None,
        prior_actions: tuple[ConversationActionReceipt, ...] = (),
        cache_key: str | None = None,
        output_tokens_limit: Callable[[], int] | None = None,
        timeout_seconds_limit: Callable[[], float | None] | None = None,
    ) -> _PhaseResult:
        """Run one framework-owned phase and stop before external execution."""
        task_time = timeout_seconds_limit() if timeout_seconds_limit is not None else None
        phase_deadline = monotonic() + (self._timeout_seconds if task_time is None else task_time)
        self._admit_request(self._phase_admission_body(
            prompt=prompt, instructions=instructions, tools=tools,
            completed_action=completed_action, prior_actions=prior_actions,
        ), autonomous=False)
        injected_backend = self._model_backend
        phase_started_at = monotonic()

        async def run(
            model_backend: Model,
            stream: Any,
            maximum_output_tokens: int | None,
            *,
            force_plain_text: bool = False,
        ) -> _PhaseResult:
            first_content_ms: int | None = None
            async def capture_events(_context: Any, events: AsyncIterator[Any]) -> None:
                nonlocal first_content_ms
                async for event in events:
                    captured = stream.capture(event)
                    if captured is None:
                        continue
                    delta, publish, final = captured
                    if first_content_ms is None:
                        first_content_ms = round((monotonic() - phase_started_at) * 1000)
                    if publish:
                        publish_conversation_text(delta, tools_disabled=not final, final_answer=final)

            active_tools = () if force_plain_text else tools
            defer = injected_backend is not None and getattr(injected_backend, "supports_deferred_loading", True)
            user_prompt, message_history, deferred_results, toolsets, output_type = native_text().prompt_feed(
                self, prompt, tools, prior_actions, completed_action, force_plain_text, bool(defer), engine())
            # One request per provider scope and usage attestation. Recoverable
            # no-output is retried by execute(), using a new journaled scope.
            agent = Agent(model_backend, instructions=instructions, retries=0)
            try:
                result = await agent.run(
                    user_prompt,
                    message_history=message_history,
                    deferred_tool_results=deferred_results,
                    output_type=output_type,
                    toolsets=toolsets,
                    model_settings=(
                        {"openai_prompt_cache_key": cache_key}
                        if cache_key is not None
                        else None
                    ),
                    usage_limits=UsageLimits(
                        request_limit=1,
                        tool_calls_limit=1 if active_tools else None,
                        input_tokens_limit=(
                            self._resource_budget.max_input_tokens
                            if self._resource_budget is not None
                            else None
                        ),
                        output_tokens_limit=maximum_output_tokens,
                    ),
                    event_stream_handler=capture_events,
                )
            except CodexProviderError:
                raise
            except ConversationModelError:
                raise
            except Exception as error:
                raise ConversationModelError(
                    "conversation provider returned an invalid response"
                ) from error

            try:
                text, action_call = native_text().prompt_result(result, tools)
            except (AssertionError, TypeError, ValueError) as error:
                raise ConversationModelError("conversation deferred action is invalid") from error

            reported = result.usage
            if reported.requests != 1:
                raise ConversationModelError(
                    "conversation provider request count is invalid"
                )
            usage = ConversationModelUsage.measured(
                model_attempts=reported.requests,
                tool_calls=int(action_call is not None),
                input_tokens=reported.input_tokens,
                output_tokens=reported.output_tokens,
            )
            completed_ms = max(0, round((monotonic() - phase_started_at) * 1000))
            if text and first_content_ms is None:
                first_content_ms = completed_ms
            return (
                text,
                action_call,
                usage,
                ConversationModelTiming(first_content_ms, completed_ms),
            )

        async def execute() -> _PhaseResult:
            dispatched_attempts = 0
            unavailable_failure: CodexProviderError | ConversationModelError | None = None
            prior_raw_usage: RawUsageAttestation | None = None
            retry_force_plain_text = False
            for attempt in range(2):
                check_cancellation()
                # Refresh before admission: retries and language repair spend
                # the same durable task balance, never a fresh response budget.
                try:
                    maximum_output_tokens = (output_tokens_limit() if output_tokens_limit is not None
                        else self._resource_budget.max_output_tokens if self._resource_budget is not None else None)
                except ConversationModelUsageError as usage_error:
                    if unavailable_failure is None:
                        raise
                    # The failed provider request has no attested usage. Keep
                    # that uncertainty and the original cause; do not renew its
                    # allowance, dispatch a retry, or report an exhausted budget.
                    raise _ProviderUnavailable(
                        "conversation provider is unavailable; retry blocked by incomplete usage",
                        model_usage=usage_error.model_usage,
                    ) from unavailable_failure
                stream = native_text().PromptStream(bool(tools))
                session = None
                request_id = None
                raw_usage = None
                raw_usage_consumed = False

                def record_failure(error: BaseException, *, retry_empty: bool = False) -> None:
                    nonlocal raw_usage, raw_usage_consumed
                    _log_model_failure(error, request_id, getattr(session, "observation", None))
                    if request_id is None and not retry_empty:
                        return
                    usage = getattr(error, "model_usage", None)
                    if usage is None and session is not None:
                        if not raw_usage_consumed:
                            raw_usage_consumed = True
                            try:
                                raw_usage = session.consume_raw_usage()
                            except CodexProviderError:
                                pass  # No unique terminal provider usage was attested.
                        if raw_usage is not None:
                            # Reuse an attestation consumed before a validation failure.
                            # Tokens are known; failed parsing may leave tool count unknown.
                            usage = ConversationModelUsage.partial(
                                model_attempts=1, tool_calls=0,
                                input_tokens=raw_usage.input_tokens, output_tokens=raw_usage.output_tokens,
                            )
                    # A direct caller also needs the first provider attestation
                    # when the second request succeeds without a journal.
                    if request_id is None:
                        return
                    try:
                        complete_current_model_request(
                            request_id, usage or ConversationModelUsage.unmeasured(),
                            outcome="failed",
                            local_stream_closed=getattr(session, "local_stream_closed", None),
                        )
                    except Exception as journal_error:
                        # Do not retry after a failed durable write, or hide the original failure.
                        raise error from journal_error

                try:
                    if injected_backend is not None:
                        request_id = begin_current_model_request()
                        dispatched_attempts += 1
                        phase = await run(
                            injected_backend, stream, maximum_output_tokens,
                            force_plain_text=retry_force_plain_text,
                        )
                    else:
                        provider = OpenAICodexProvider(
                            OpenAICodexProviderSettings(
                                endpoint=self._endpoint,
                                model_name=self._model,
                                timeout_seconds=max(0.000001, phase_deadline - monotonic()),
                                reasoning_effort=self._reasoning_effort,
                                maximum_request_bytes=_MAX_STREAM_BYTES,
                                maximum_response_bytes=_MAX_STREAM_BYTES,
                                namespace_functions=False,
                            ),
                            credential_loader=self._load_auth,
                        )
                        async with provider as session:
                            request_id = begin_current_model_request()
                            dispatched_attempts += 1
                            phase = await run(
                                session.model, stream, maximum_output_tokens,
                                force_plain_text=retry_force_plain_text,
                            )
                            raw_usage_consumed = True
                            raw_usage = session.consume_raw_usage()
                        usage = phase[2]
                        if (
                            usage.measurement != "measured"
                            or usage.input_tokens != raw_usage.input_tokens
                            or usage.output_tokens != raw_usage.output_tokens
                        ):
                            raise ConversationModelError(
                                "conversation provider usage attestation differs"
                            )
                except CodexProviderError as error:
                    record_failure(error)
                    if (
                        error.category == "credentials_rejected"
                        and session is not None
                        and session.access_token_sha256 is not None
                    ):
                        with self._credential_lock:
                            self._rejected_token_sha256 = session.access_token_sha256
                    if (
                        attempt == 0
                        and error.category == "unavailable"
                        and not stream.started
                    ):
                        unavailable_failure = error
                        continue
                    if error.category == "deadline":
                        raise ConversationModelDeadlineExceeded(
                            "conversation provider deadline exceeded"
                        ) from error
                    elif error.category == "rate_limited":
                        from eva.adapters.model.contracts import ConversationModelRateLimited
                        raise ConversationModelRateLimited("conversation provider rate limited") from error
                    elif error.category == "credentials_rejected":
                        message = "conversation credentials were rejected"
                    elif error.category == "unavailable":
                        raise _ProviderUnavailable("conversation provider is unavailable") from error
                    else:
                        message = "conversation provider returned an invalid response"
                    raise ConversationModelError(message) from error
                except (Exception, asyncio.CancelledError) as error:
                    retry_empty = (
                        attempt == 0
                        and (session is not None or completed_action is not None or stream.thinking)
                        and not stream.started
                        and isinstance(error, ConversationModelError)
                        and isinstance(error.__cause__, UnexpectedModelBehavior)
                    )
                    record_failure(error, retry_empty=retry_empty)
                    if retry_empty:
                        unavailable_failure = error
                        prior_raw_usage = raw_usage
                        # Without a receipt the requested action has not happened.
                        # Keep exactly the tools authorized for this first phase.
                        retry_force_plain_text = completed_action is not None
                        continue
                    raise
                complete_current_model_request(
                    request_id, phase[2],
                    local_stream_closed=getattr(session, "local_stream_closed", None),
                )
                if dispatched_attempts == 2:
                    phase = native_text().prompt_retry(phase, prior_raw_usage)
                with self._credential_lock:
                    self._rejected_token_sha256 = None
                return phase
            raise AssertionError("conversation retry loop exhausted")

        async def bounded_execute() -> _PhaseResult:
            async with asyncio.timeout(max(0.0, phase_deadline - monotonic())):
                return await run_cancellable(execute)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise ConversationModelError(
                "synchronous conversation port cannot run inside an event loop"
            )
        try:
            return asyncio.run(bounded_execute())
        except TimeoutError as error:
            raise ConversationModelDeadlineExceeded(
                "conversation provider deadline exceeded"
            ) from error

    def generate_tool_free_text(
        self, *, prompt: str, instructions: str
    ) -> ConversationModelResult:
        """Generate one bounded text result without exposing any model tool."""

        text, action_call, usage, timing = self._run_pydantic_phase(
            prompt=prompt, instructions=instructions,
            cache_key=native_text().prompt_tool_free(prompt, instructions))
        if action_call is not None or not text.strip():
            raise ConversationModelError(
                "tool-free conversation returned invalid output"
            )
        self._enforce_reported_usage(usage)
        return ConversationModelResult(
            text=text.strip(),
            provider=f"chatgpt-codex:{self._model}",
            usage=usage,
            timing=timing,
        )

    def with_context_archive(self, archive):
        """Bind a task's authorization callback without mutating the shared model."""
        from copy import copy
        model = copy(self)
        model._context_archive = archive
        return model

    @staticmethod
    def _archive_read_overview(turn, overview, archive):
        """Archive only this host's validated historical navigation index."""
        if not overview or archive is None:
            return overview
        return native_text().prompt_archive(turn, overview, archive, engine())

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
        context_archive=None,
    ) -> ConversationModelResult:
        preferred = preference_for_turn(turn, memory, self._conversation_tool_descriptors, available_actions,
                                        completed_action, prior_actions, self_context, self._discoverable_action_names)
        token = _PROMPT_COUNT.set(native_text().PromptCount())
        try:
            with direct_tool_hints(preferred or frozenset()):
                return self._generate_with_catalog(turn, identity, memory, recent_messages, available_actions,
                    completed_action, prior_actions, self_context, context_archive, preferred)
        finally:
            _PROMPT_COUNT.reset(token)

    def _generate_with_catalog(
        self, turn: ConversationTurn, identity: IdentityProfile, memory: PresenceMemory,
        recent_messages: tuple[RecentConversationMessage, ...], available_actions: tuple[str, ...],
        completed_action: ConversationActionReceipt | None, prior_actions: tuple[ConversationActionReceipt, ...],
        self_context: tuple[str, ...], context_archive, preferred: frozenset[str] | None,
    ) -> ConversationModelResult:
        from eva.application.model_routing import for_request
        self = for_request(self, turn, completed_action, prior_actions)
        local_time = datetime.fromisoformat(turn.occurred_at.replace("Z", "+00:00")).astimezone(self._conversation_timezone)
        self_context = (*self_context,
            f"Tijdstip van dit actuele bericht (UTC): {turn.occurred_at}. "
            f"Lokale tijd in de ingestelde tijdzone {self._conversation_timezone.key}: {local_time.isoformat()}. "
            f"Vandaag: {local_time.date()}; morgen: {local_time.date() + timedelta(days=1)}; "
            f"overmorgen: {local_time.date() + timedelta(days=2)}. "
            "Gebruik deze lokale kalenderdatums voor relatieve datums, tenzij de spreker expliciet "
            "een andere tijdzone of datum bedoelt. Neem geen huidige "
            "datum over uit oudere gesprekken of herinneringen. Geef bij een zoekopdracht "
            "de bijbehorende concrete datum mee; verzin geen andere datum.")
        guest = guest_turn(turn) or guest_turn(memory.recall)
        if guest:
            if completed_action is not None or prior_actions:
                raise ValueError("Guest conversations cannot carry action history")
            available_actions = ()
        if turn.audience.kind == "household":
            self_context = (*self_context,
                "Kanaalcontext: dit is een gedeeld huishoudelijk gesprek. De spreker is niet "
                "geauthenticeerd; een speakerapparaat is geen persoon. Een genoemde naam is "
                "gespreksinformatie, geen toegangsbewijs voor privégegevens of eigenaarbevoegdheden.")
        from eva.application.voice_context import current_voice_context, SPEAK_DESCRIPTOR
        action_tools, receipts = native_text().prompt_action_set(
            self._conversation_tools, available_actions, turn, current_voice_context(), prior_actions, completed_action)
        archive = context_archive if context_archive is not None else self._context_archive
        if "use_connector_tool" not in available_actions:
            archive = None
        original_self_context = self_context
        selected_receipts, read_overview = self._receipt_context_selection(
            receipts, archive_discovery_reads=archive is not None)
        if read_overview:
            read_overview = self._archive_read_overview(turn, read_overview, archive)
            prior_actions = selected_receipts[:-1]
            self_context = (*self_context, read_overview)
        from eva.application.background_execution import background_execution_namespace
        background = bool(receipts) and background_execution_namespace(turn) is not None
        checkpoint_due = engine().research_checkpoint_due(
            receipts, available_actions, archived_job=background and archive is not None)
        original_actions = available_actions
        available_actions, discovery_guidance, self_context = phase_catalog(
            available_actions, self._discoverable_action_names, receipts, preferred, background, self_context, turn)
        social = not available_actions and not receipts and self.prefers_tool_free_contact(turn) and memory.recall.projection_version == DEFERRED_MEMORY_PROJECTION
        pydantic_catalog, offer_memory = native_text().model_tools(
            available_actions, action_tools, receipts, not guest and not social,
            SPEAK_DESCRIPTOR.name, _registry()["_MEMORY_SEARCH_TOOL"])
        if current_voice_context() is not None and SPEAK_DESCRIPTOR.name in available_actions:
            pydantic_catalog = tuple(_voice_preamble_tool(tool) for tool in pydantic_catalog)
        prompt = conversation_prompt(turn)
        window = recent_messages[-12:]
        starts = native_text().model_history(window)
        compact, first = native_text().prompt_window(
            turn, window, starts,
            preferred is not None and not receipts and offer_memory and current_voice_context() is None
            and "discover_tools" in available_actions)
        selected_recent = window[first:]
        shorter_windows = (offset for offset in starts if offset > first)
        omitted = bool(first)
        sizes = {} if os.getenv("EVA_PROMPT_METRICS") == "1" else None
        local_reads_deferred = False
        scene = conversation_scene(turn, guest=guest, social=social, after_action=bool(receipts))
        personal = scene not in {"", "shared"}
        while True:
            instructions = (guest_reply(identity.maximum_reply_words) + shared_tone(_read_live_json_cached)) if guest else self._instructions(
                identity, memory, selected_recent,
                available_actions=available_actions, greeting=social and scene != "shared" and plain_greeting(turn.text),
                private_dialogue=turn.audience.kind == "private_person", social_contact=social, scene=scene,
                completed_action=completed_action, self_context=self_context, compact=compact, sizes=sizes, original_actions=original_actions,
            )
            if personal:
                instructions += response_cue(scene, selected_recent, social=social, after_action=bool(receipts))
            instructions += discovery_guidance + (reference_focus(turn, selected_recent, available_actions) if not guest and not social else "")
            if checkpoint_due:
                instructions += (
                    "\nJe hebt meerdere lokale bronselecties gelezen. Maak of actualiseer je "
                    "werknotities. Leg nu met save_work_progress de werkelijk gelezen "
                    "bevindingen, hun bronverwijzingen, concrete resterende vragen en "
                    "eerstvolgende opleveractie vast voordat je verder onderzoekt. "
                    "Behoud alle bestaande stap-ID's. Herhaal niet alleen het plan. "
                    "Vul ontbrekende feiten niet in en sla geen credentials op. "
                    "Deze opslag bevestigt werknotities, geen extern effect of "
                    "taakafronding. Alle gewone aangeboden tools blijven beschikbaar; "
                    "een beperkt aanbod uit een eerdere fase is geen blijvende blokkade."
                )
            if omitted and not social:
                instructions += (
                    "\nOudere gespreksbeurten zijn buiten deze invoer gelaten, niet "
                    "gewist. Gebruik geheugenzoeken als ontbrekende geschiedenis "
                    "nodig is; verzin die niet en voer geen onduidelijke verwijzing uit."
                )
            try:
                envelope = self._phase_admission_body(
                    prompt=prompt, instructions=instructions,
                    tools=pydantic_catalog, completed_action=completed_action,
                    prior_actions=prior_actions,
                )
                self._admit_request(envelope, autonomous=False)
                break
            except ConversationModelInputBudgetExceeded:
                # Only an actual full-envelope misfit may move older validated
                # pure local reads to their existing authorized source readers.
                if not local_reads_deferred:
                    local_reads_deferred = True
                    deferred, overview = self._receipt_context_selection(
                        receipts, defer_local_reads=True, archive_discovery_reads=archive is not None)
                    if overview and len(deferred) < len(prior_actions) + 1:
                        prior_actions = deferred[:-1]
                        overview = self._archive_read_overview(turn, overview, archive)
                        self_context = (*original_self_context, overview)
                        continue
                # Keep the latest exchange intact: a short confirmation must not
                # lose the proposal it refers to. Never trim identity, current
                # input, recalled facts, active work or the latest tool receipt.
                start = next(shorter_windows, None)
                if start is None:
                    raise
                selected_recent = window[start:]
                omitted = True
        if sizes is not None:
            _report_prompt_sizes(sizes, envelope)
        if read_overview and archive is not None and completed_action is not None:
            prior_actions = self._retain_working_reads(receipts, prior_actions, completed_action,
                prompt=prompt, instructions=instructions, tools=pydantic_catalog, compact_history=True)
        initial_output_limit = background_model_output_limit(turn)
        if initial_output_limit is None and self._resource_budget is not None and set(available_actions).intersection({"maak_en_publiceer_creatie", "beheer_wandscherm", "build_and_run_capability", "beheer_eva_extensies", "voer_systeem_en_engineering_uit", "aide2_zelfontwikkeling_en_herstel"}):
            initial_output_limit = max(self._resource_budget.max_output_tokens, 8192)
        task_output_limit = (None if initial_output_limit is None else lambda: initial_output_limit if (limit := background_model_output_limit(turn)) is None else limit)
        usages: list[ConversationModelUsage] = []
        timings: list[ConversationModelTiming] = []
        def run_phase(guidance: str):
            return self._run_pydantic_phase(
                prompt=prompt, instructions=guidance, tools=pydantic_catalog,
                completed_action=completed_action, prior_actions=prior_actions,
                cache_key=self._cache_key(turn), output_tokens_limit=task_output_limit,
                timeout_seconds_limit=lambda: background_model_time_limit(turn),
            )

        text, action_call, usage, timing = run_phase(instructions)
        usages.append(usage)
        timings.append(timing)
        if (
            action_call is None
            and text.strip()
            and identity.identity_pack is not None
            and identity.identity_pack.language.startswith("nl")
            and _contains_foreign_script(text)
        ):
            used = ConversationModelUsage.aggregate(tuple(usages))
            if (self._resource_budget is not None
                    and used.input_tokens is not None
                    and used.input_tokens >= self._resource_budget.max_input_tokens):
                raise ConversationModelError(
                    "conversation input budget exhausted before language repair", model_usage=used,
                )
            text, action_call, usage, timing = run_phase(
                instructions
                + "\n\nJe vorige formulering bevatte onverwacht tekens uit een "
                "andere schrifttaal. Formuleer het antwoord opnieuw, volledig "
                "in natuurlijk Nederlands en zonder de inhoud of bewijsgrenzen "
                "te veranderen."
            )
            usages.append(usage)
            timings.append(timing)
        return native_text().prompt_finish(
            self, text, action_call, available_actions, offer_memory, usages, timings, initial_output_limit)

    def explore(self, claim: PersonalInterestClaim) -> PersonalInterestExploration:
        """Do one bounded cold-path exploration of Eva's durable own goal."""

        body = native_text().prompt_explore(self, claim)
        text, action_call = self._request_autonomous(body)
        if action_call is not None or not text.strip():
            raise ConversationModelError("personal exploration returned invalid output")
        if len(text.split()) > 180:
            raise ConversationModelError("personal exploration exceeded its word limit")
        return PersonalInterestExploration(text.strip(), f"chatgpt-codex:{self._model}")

    def choose_repository_improvement(
        self, snapshot: RepositorySnapshot
    ) -> RepositoryImprovementProposal:
        """Choose one real failed quality check from a bounded repository snapshot."""

        body = native_text().prompt_improvement(self, snapshot, _registry()["_REPOSITORY_PROPOSAL_TOOL"])
        text, call = self._request_autonomous(body)
        if text.strip() or call is None or call.name != _REPOSITORY_PROPOSAL_ACTION:
            raise ConversationModelError("repository improvement selection is invalid")
        try:
            proposal = RepositoryImprovementProposal(**call.arguments)
        except (TypeError, ValueError) as error:
            raise ConversationModelError(
                "repository improvement proposal is invalid"
            ) from error
        failed = {item.check_id: item for item in snapshot.failed_checks}
        selected = failed.get(proposal.check_id)
        if selected is None or selected.target_path != proposal.target_path:
            raise ConversationModelError(
                "repository improvement selected no evidenced failed check"
            )
        return proposal

    def native_research_timeout_seconds(self) -> float:
        """Use the admitted background phase without extending foreground research."""
        from eva.application.background_execution import has_background_execution
        ceiling = 120.0 if has_background_execution() else 55.0
        return min(self._research_timeout_seconds, ceiling)

    def research_configuration_sha256(self) -> str:
        from dataclasses import asdict
        if self._resource_budget is None or self.autonomous_admission_blocker() is not None:
            raise ConversationModelError("research has no bounded subscription authority")
        return hashlib.sha256(canonical_json_bytes({
            "protocol": "existing-public-web-research-v2",
            "public_input_policy": "abstract-projection-host-checks-v1",
            "research_descriptor": _registry()["_ACTION_TOOLS"][_CURRENT_RESEARCH_ACTION],
            "endpoint": self._endpoint, "model": self._model,
            "reasoning_effort": self._reasoning_effort,
            "instructions": _CURRENT_RESEARCH_INSTRUCTIONS,
            "topic_instructions": _TOPIC_RESEARCH_INSTRUCTIONS,
            "tools": [{"search_context_size": "low", "type": "web_search"}],
            "timeout_milliseconds": int(self.native_research_timeout_seconds() * 1000),
            "authentication_attempts": 1,
            "max_tool_calls": self._research_maximum_tool_calls,
            "budget": asdict(self._resource_budget),
        })).hexdigest()

    def research_request_payload(self, *, question: str, options: tuple[str, ...], research_mode: str = "comparison"):
        """Exact provider body; private motivation and review fields are never included."""
        return native_text().prompt_research(self, question, options, research_mode)

    def research_current_options(
        self,
        *,
        question: str,
        title: str,
        options: tuple[str, ...],
        researched_at: str,
        research_mode: str = "comparison",
        output_tokens_limit: int | None = None,
    ) -> ResearchArtifact:
        """Run one explicit web-grounded research task outside ordinary chat."""

        if output_tokens_limit is not None:
            from eva.application.background_execution import has_background_execution
            if (not has_background_execution() or type(output_tokens_limit) is not int
                    or output_tokens_limit <= 0):
                raise ConversationModelError("task research output allowance is invalid")

        question = question.strip()
        title = title.strip()
        if (
            not question
            or len(question) > 2_000
            or not title
            or len(title) > 200
            or not 1 <= len(options) <= 5
            or any(not option.strip() or len(option) > 120 for option in options)
        ):
            raise ValueError("research request is invalid")
        options = tuple(option.strip() for option in options)
        body = self.research_request_payload(question=question, options=options, research_mode=research_mode)
        (content, cited, consulted), usage = self._request_research(
            body, output_tokens_limit=output_tokens_limit)
        content, sources = native_text().prompt_coverage(content, cited, consulted, options, research_mode, usage)
        try:
            return ResearchArtifact(
                title=title,
                question=question,
                content=content.strip(),
                sources=sources,
                researched_at=researched_at,
                provider=f"chatgpt-codex-web-search:{self._model}",
                usage=usage,
            )
        except ValueError as error:
            raise ConversationModelError("web research artifact is invalid", model_usage=usage) from error

    supports_private_context_search = True
    private_opportunity_profile = "private-person-context-orientation-contract-v12"

    @request_series()
    def _request_private_opportunity(self, body, search):
        """One optional read through the existing private memory port, then decide.

        No action is executed here. A second memory search is never offered; a
        lost provider response retains the existing uncertain-usage boundary.
        """
        initial = native_text().prompt_search(body, _registry()["_MEMORY_SEARCH_TOOL"])
        (text, call), first_usage = self._request_using(
            initial, self._parse_sse, autonomous=True, include_usage=True)
        if text.strip() or call is None or call.name != MEMORY_SEARCH_ACTION:
            return (text, call), first_usage
        arguments = call.arguments
        if (not isinstance(arguments, dict) or set(arguments) != {"query_text"}
                or not isinstance(arguments["query_text"], str)
                or not arguments["query_text"].strip()
                or len(arguments["query_text"].encode("utf-8")) > 1024):
            error = ConversationModelError("private memory search request is invalid", model_usage=first_usage)
            error.validation_failure_stage = "sensory_decision"
            error.validation_failure_code = "invalid_private_memory_search"
            raise error
        try:
            result = search(arguments["query_text"])
            final = native_text().prompt_search_result(body, call, result)
        except Exception as cause:
            error = ConversationModelError("private memory search was not admitted", model_usage=first_usage)
            error.validation_failure_stage = "sensory_decision"
            error.validation_failure_code = "private_memory_search_not_admitted"
            raise error from cause
        try:
            (text, call), final_usage = self._request_using(
                final, self._parse_sse, autonomous=True, include_usage=True)
        except ConversationModelInputBudgetExceeded as cause:
            # This typed guard runs before provider dispatch. The first response
            # was measured; do not freeze this source as lost second usage.
            if first_usage.measurement != "measured":
                raise
            error = ConversationModelError("private search continuation exceeds its input budget", model_usage=first_usage)
            error.validation_failure_stage = "sensory_decision"
            error.validation_failure_code = "private_search_continuation_input_budget"
            raise error from cause
        return (text, call), ConversationModelUsage.aggregate((first_usage, final_usage))

    def _private_opportunity_instructions(self, identity: IdentityProfile, *, private_contact_allowed: bool = False) -> str:
        return native_text().review_opportunity(identity, self._identity_instructions(identity),
            shared_tone(_read_live_json_cached, "initiative"), private_contact_allowed)

    def evaluate_sensory_event(
        self,
        event: SensoryEvent,
        identity: IdentityProfile,
        memory: PresenceMemory,
        attention: ResidentAttentionDecision | None = None,
        initiative_history: tuple[dict[str, str], ...] = (),
        initiative_capabilities: tuple[str, ...] = (),
        initiative_source_outcomes: tuple[dict, ...] = (),
        private_contact_allowed: bool = False,
        private_context_search: Callable[[str], dict] | None = None,
        private_day_context: dict | None = None,
        household_proposal_context: dict | None = None,
    ) -> FreeWillDecision:
        native_text().review_guard(event, private_contact_allowed, initiative_source_outcomes,
                                   private_context_search, private_day_context, household_proposal_context)
        private = event.source == "initiative-review"
        header = (self._private_opportunity_instructions(identity, private_contact_allowed=private_contact_allowed)
                  if private else f"Je bent {identity.name}. {identity.description} "
                  f"{self._identity_instructions(identity)}{shared_tone(_read_live_json_cached, 'notice')}")
        body = native_text().prompt_sensory(
            self, event, memory, attention, initiative_history, initiative_capabilities, initiative_source_outcomes,
            private_day_context, household_proposal_context,
            native_text().review_prompt(header, event.source, ORIENTATION_GUIDANCE, attention),
            _private_opportunity_tool() if private else _registry()["_FREE_WILL_TOOL"])
        from eva.adapters.model.private_draft_review import draft_choice_allowed, prepare_draft_review
        draft_mode = None
        if event.source == "initiative-review" and "private_capability_context" in event.payload:
            draft_mode = prepare_draft_review(body, f"Je bent {identity.name}. {identity.description} "
                f"{self._identity_instructions(identity)}{shared_tone(_read_live_json_cached, 'initiative')}", private_contact_allowed)
        exchange = event.source == "initiative-review" and event.payload.get("review_cause") == "recent_private_exchange"
        family = event.source == "initiative-review" and event.payload.get("review_cause") == "private_family_moment"
        if exchange or family:
            character = self._identity_instructions(identity) + "\n" + _live_eva_profile_instructions(memory, "initiative")
            if family:
                if not private_contact_allowed:
                    raise ValueError("family review requires a current private contact mandate")
                prepare_family_contact(body, identity.name, character, private_day_context, revisit=event.payload.get("exchange_revisit") is True)
            else:
                prepare_followup(body, identity.name, character, private_contact_allowed, private_day_context,
                                 revisit=event.payload.get("exchange_revisit") is True)
            private_context_search = None  # The host already selected the single current source.
        try:
            if draft_mode is not None or private_context_search is None:
                (text, action_call), usage = self._request_using(
                    body, self._parse_sse, autonomous=True, include_usage=True)
            else:
                (text, action_call), usage = self._request_private_opportunity(body, private_context_search)
        except ConversationModelUsageError as error:
            raise AutonomousUsageUncertain("autonomous provider usage is unverified") from error
        def rejected(message, code):
            # A completed response has known usage even when its decision is invalid.
            error = ConversationModelError(message, model_usage=usage)
            error.validation_failure_stage = "sensory_decision"
            error.validation_failure_code = code
            return error

        if text.strip() or action_call is None or action_call.name != _FREE_WILL_ACTION:
            raise rejected("sensory decision response is invalid", "invalid_response")
        arguments = action_call.arguments
        issue = native_text().review_response(arguments, event)
        # Check the response envelope first. A forbidden proposal is a scope
        # violation even when its internal fields are also malformed.
        if issue is not None and issue[1] != "invalid_initiative_fields":
            raise rejected(*issue)
        disposition = arguments["disposition"]
        expression = arguments["expression"]
        reason = arguments["reason"]
        urgency = arguments["urgency"]
        if not draft_choice_allowed(draft_mode, arguments, private_contact_allowed):
            raise rejected("draft review exceeds its scope", "invalid_private_draft_review")
        if (family or exchange) and not allowed_followup(arguments, private_contact_allowed, context=private_day_context,
                                              revisit=event.payload.get("exchange_revisit") is True):
            raise rejected("private follow-up exceeds its scope", "invalid_private_followup")
        if issue is not None:
            raise rejected(*issue)
        raw_initiative = arguments.get("initiative")
        try:
            from eva.application.resident_attention import NextAttention
            feedback_application = arguments.get("feedback_application")
            if feedback_application is not None:
                from eva.application.human_understanding import validate_feedback_application
                validate_feedback_application(feedback_application)
                if event.source != "initiative-review":
                    raise ValueError("private feedback cannot enter a shared decision")
                source = next((item for item in initiative_history
                    if item.get("intent_id") == feedback_application.get("intent_id")), None)
                if source is None:
                    raise ValueError("feedback source is unavailable")
                validate_feedback_application(feedback_application, source=source)
            raw_attention = arguments.get("next_attention")
            next_attention = None if raw_attention is None else NextAttention.from_payload(raw_attention)
            initiative = None if raw_initiative is None else PersonalInitiativeProposal(**raw_initiative)
            return FreeWillDecision(
                disposition,
                reason.strip(),
                urgency,
                f"chatgpt-codex:{self._model}",
                None if expression is None else expression.strip(),
                usage=usage,
                initiative=initiative,
                next_attention=next_attention,
                feedback_application=feedback_application,
            )
        except ValueError as error:
            codes = {
                "free-will reason is invalid": "invalid_reason",
                "free-will expression is invalid": "invalid_expression",
                "expressed free-will decision requires urgency": "invalid_response_urgency",
                "silent free-will decision cannot have an expression": "invalid_silence_expression",
                "personal initiative proposal is invalid": "invalid_initiative",
                "next attention reason is invalid": "invalid_attention_reason",
                "next attention time must be canonical UTC": "invalid_attention_time",
                "next attention time must be a UTC timestamp": "invalid_attention_time",
                "next attention fields are invalid": "invalid_attention_fields",
                "timestamp must use YYYY-MM-DDTHH:MM:SSZ": "invalid_attention_time",
            }
            raise rejected("sensory decision is invalid",
                codes.get(str(error), "invalid_decision")) from error

    def _request(
        self, body: dict[str, Any]
    ) -> tuple[str, ConversationActionCall | None]:
        return self._request_using(body, self._parse_sse)

    def _request_autonomous(
        self, body: dict[str, Any]
    ) -> tuple[str, ConversationActionCall | None]:
        self._admit_request(body, autonomous=True)
        return self._request(body)

    def _request_research(
        self, body: dict[str, Any], *, output_tokens_limit: int | None = None
    ) -> tuple[tuple[str, tuple[ResearchSource, ...], tuple[ResearchSource, ...]], ConversationModelUsage]:
        return self._request_using(
            body,
            self._parse_research_sse,
            timeout_seconds=(self.native_research_timeout_seconds()
                if _native_research_context() else self._research_timeout_seconds),
            include_usage=True,
            provider_managed_research_input=True,
            output_tokens_limit=output_tokens_limit,
        )

    @request_phase()
    def _request_using(
        self,
        body: dict[str, Any],
        parser: Any,
        *,
        timeout_seconds: float | None = None,
        autonomous: bool = False,
        include_usage: bool = False,
        include_timing: bool = False,
        provider_managed_research_input: bool = False,
        output_tokens_limit: int | None = None,
    ) -> Any:
        if provider_managed_research_input and (
            parser != self._parse_research_sse or not include_usage or autonomous
            or body.get("tools") != [{"search_context_size": "low", "type": "web_search"}]
            or self._endpoint != "https://chatgpt.com/backend-api/codex/responses"
        ):
            raise ConversationModelError("provider-managed research input scope is invalid")
        if output_tokens_limit is not None and (
            not provider_managed_research_input or type(output_tokens_limit) is not int
            or output_tokens_limit <= 0
        ):
            raise ConversationModelError("task research output allowance is invalid")
        self._admit_request(body, autonomous=autonomous)
        last_auth: tuple[str, str] | None = None
        research_deadline = (
            monotonic() + (timeout_seconds or self._timeout_seconds)
            if provider_managed_research_input else None
        )
        attempts = 1 if provider_managed_research_input and _native_research_context() else 2
        for attempt in range(attempts):
            auth = self._load_auth()
            expires_at = self._jwt_expiry(auth[0])
            if expires_at is not None and expires_at <= datetime.now(tz=UTC):
                raise ConversationModelError("conversation access token is expired")
            if attempt and auth == last_auth:
                break
            last_auth = auth
            request = urllib.request.Request(
                self._endpoint,
                data=canonical_json_bytes(body),
                method="POST",
                headers={
                    "Accept": "text/event-stream",
                    "Authorization": f"Bearer {auth[0]}",
                    "Content-Type": "application/json",
                    "OpenAI-Account-ID": auth[1],
                    "OpenAI-Beta": "responses=experimental",
                    "Origin": "https://chatgpt.com",
                    "User-Agent": "codex_cli_rs/0.0.0 (Eva)",
                    "originator": "codex_cli_rs",
                    "session-id": str(body.get("prompt_cache_key") or hashlib.sha256(f"eva-sse:{self._model}".encode()).hexdigest()[:32]),
                },
            )
            with direct_attempt(body, research=parser == self._parse_research_sse) as measurement:
                try:
                    started_at = monotonic()
                    response = (
                        open_research_response(request, deadline=research_deadline,
                                               maximum_bytes=_MAX_STREAM_BYTES)
                        if research_deadline is not None else urllib.request.urlopen(
                            request, timeout=timeout_seconds or self._timeout_seconds
                        )
                    )
                except urllib.error.HTTPError as error:
                    if type(error.code) is int and 100 <= error.code <= 599:
                        measurement.fields["response_status"] = error.code
                    if error.code in {401, 403} and attempt == 0:
                        continue
                    if error.code in {401, 403}:
                        with self._credential_lock:
                            self._rejected_token_sha256 = hashlib.sha256(
                                auth[0].encode()
                            ).hexdigest()
                    detail = error.read(1024).decode("utf-8", errors="replace")
                    failure = ConversationModelError(
                        f"conversation provider returned HTTP {error.code}: {detail}"
                    )
                    if type(error.code) is int and 100 <= error.code <= 599:
                        setattr(failure, "failure_http_status_code", error.code)
                    raise failure from error
                except (TimeoutError, socket.timeout, urllib.error.URLError) as error:
                    raise ConversationModelError(
                        "conversation provider is unavailable"
                    ) from error
                try:
                    status = getattr(response, "status", None)
                    if type(status) is int and 100 <= status <= 599:
                        measurement.fields["response_status"] = status
                    with self._credential_lock:
                        self._rejected_token_sha256 = None
                    try:
                        terminal_usage: list[tuple[int, int]] = []
                        hosted_search_ids: set[str] | None = (
                            set() if parser == self._parse_research_sse else None
                        )
                        capture_finished = False

                        def captured_stream():
                            nonlocal capture_finished
                            yield from self._capture_terminal_usage(
                                response, terminal_usage, hosted_search_ids=hosted_search_ids,
                                measurement=measurement, observe_only=self._resource_budget is None and not include_usage,
                            )
                            capture_finished = True

                        frames = captured_stream()
                        # Native collectors consume the already decoded events.
                        # Other parsers still receive the original HTTP lines.
                        stream = (
                            _CapturedEvents(frames)
                            if parser is self._parse_sse or parser is self._parse_research_sse
                            else (raw for raw, _, _ in frames)
                        )
                        try:
                            parsed = (
                                parser(
                                    stream,
                                    started_at=started_at,
                                    tools_disabled=body.get("tool_choice") == "none",
                                )
                                if include_timing
                                else parser(stream)
                            )
                        except ConversationModelError as error:
                            # Validation can fail after a complete paid response.
                            # A truncated/contradictory stream is never measured here.
                            if (include_usage and hosted_search_ids is not None
                                    and capture_finished and len(terminal_usage) == 1
                                    and error.model_usage is None):
                                error.model_usage = ConversationModelUsage.measured(
                                    model_attempts=attempt + 1, tool_calls=len(hosted_search_ids),
                                    input_tokens=terminal_usage[0][0], output_tokens=terminal_usage[0][1])
                            raise
                        if research_deadline is not None:
                            check_cancellation()
                            if monotonic() >= research_deadline:
                                raise ConversationModelError("research provider deadline expired")
                        if self._resource_budget is None and not include_usage:
                            return parsed
                        usage = native_text().prompt_terminal_usage(parsed, hosted_search_ids, terminal_usage, attempt)
                        self._enforce_reported_usage(
                            usage, provider_managed_research_input=provider_managed_research_input,
                            output_tokens_limit=output_tokens_limit,
                        )
                        return (parsed, usage) if include_usage else parsed
                    except (TimeoutError, socket.timeout, urllib.error.URLError) as error:
                        raise ConversationModelError(
                            "conversation provider is unavailable"
                        ) from error
                finally:
                    response.close()
        if last_auth is not None:
            with self._credential_lock:
                self._rejected_token_sha256 = hashlib.sha256(
                    last_auth[0].encode()
                ).hexdigest()
        raise ConversationModelError("conversation credentials were rejected")

    def existing_subscription_autonomy(self, *, tenant_id: str, installation_id: str) -> bool:
        """Identify the existing scoped subscription route without spending or refreshing.

        Lease validity, provider limits and measured per-request usage are still
        checked by the normal dispatch. This grants no access to another endpoint.
        """
        budget = self._resource_budget
        return (budget is not None and budget.tenant_id == tenant_id
                and budget.installation_id == installation_id
                and budget.unknown_cost_policy == "block_autonomous_spend"
                and self._endpoint == _CODEX_SUBSCRIPTION_ENDPOINT)

    def autonomous_admission_blocker(self) -> AutonomousAdmissionBlocker | None:
        """Existing subscription use is not a new external spending commitment.

        This adapter uses only the existing access lease; it does not buy credits
        or fall back to API-key billing. Authentication, provider limits and
        per-request usage checks still apply. Other endpoints are not admitted
        under that subscription authority. No daily allowance is invented here.
        """
        if (self._resource_budget is not None
                and self._resource_budget.unknown_cost_policy == "block_autonomous_spend"
                and self._endpoint != _CODEX_SUBSCRIPTION_ENDPOINT):
            return "unverified_model_cost"
        return None

    def _admit_request(self, body: dict[str, Any], *, autonomous: bool) -> None:
        from eva.application.initiative_execution import current_initiative
        autonomous = autonomous or current_initiative() is not None
        budget = self._resource_budget
        if autonomous and self.autonomous_admission_blocker() is not None:
            raise ConversationModelError("autonomous model spend has no verified price")
        if budget is None:
            return
        try:
            from eva.application.voice_context import current_voice_context
            registered = getattr(self, "_conversation_tools", {})
            if not native_text().prompt_catalog_valid(body.get("tools"), registered, current_voice_context()):
                raise ConversationModelError("conversation deferred tool catalog is invalid")
            # Count the complete, unchanged envelope with real BPE rather than
            # treating each UTF-8 byte as a token. Include the entire deferred
            # catalog conservatively; never drop receipts to make it fit.
            counter = _PROMPT_COUNT.get() or native_text().PromptCount()
            local_input_token_estimate = (counter.tokens(canonical_json_bytes(body), _input_tokenizer, ordinary_length)
                                          + _INPUT_FRAMING_RESERVE_TOKENS)
        except (TypeError, ValueError) as error:
            raise ConversationModelError(
                "conversation request is not a bounded canonical payload"
            ) from error
        if local_input_token_estimate > budget.max_input_tokens:
            raise _InputBudgetError(
                "conversation request exceeds the runtime input budget"
            )

    def _enforce_reported_usage(
        self,
        usage: ConversationModelUsage,
        *,
        maximum_model_attempts: int = 2,
        provider_managed_research_input: bool = False,
        output_tokens_limit: int | None = None,
    ) -> None:
        issue = native_text().prompt_usage(usage, self._resource_budget, maximum_model_attempts,
                                           provider_managed_research_input, output_tokens_limit)
        if issue is None:
            return
        dimension, limit = issue
        if dimension == "unmeasured":
            raise ConversationModelError("conversation provider usage is unmeasured")
        logging.getLogger(__name__).warning(
            "Model %s budget exceeded: measured_input=%d measured_output=%d limit=%d",
            dimension, usage.input_tokens, usage.output_tokens, limit,
        )
        raise ConversationModelError(
            f"conversation provider exceeded the runtime {dimension} budget", model_usage=usage
        )

    @staticmethod
    def _capture_terminal_usage(
        response: Any, retained: list[tuple[int, int]], *,
        hosted_search_ids: set[str] | None = None,
        measurement: RequestMeasurement | None = None, observe_only: bool = False,
    ) -> Iterator[tuple[bytes, str | None, dict[str, Any] | None]]:
        terminal = native_text().PromptTerminal(observe_only)
        for raw, line, kind, data in _iter_sse_lines(response, "conversation"):
            terminal.record(line, kind, data, retained, hosted_search_ids)
            yield raw, kind, data
        if measurement is not None and terminal.measurable and len(retained) == 1:
            measurement.usage(*retained[0], terminal.cached)

    def _load_auth(self) -> tuple[str, str]:
        try:
            raw = read_shared_runtime_file_bytes(
                str(self._auth_file),
                setting_name="conversation auth lease",
                owner_uid=_MODEL_LEASE_OWNER_UID,
                reader_gid=_MODEL_LEASE_READER_GID,
                required_mode=_MODEL_LEASE_FILE_MODE,
            )
            value = json.loads(raw.decode("utf-8"))
        except (
            OSError,
            RuntimeError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ) as error:
            raise ConversationModelError(
                "conversation auth file is unavailable"
            ) from error
        return model_access_credentials(value, error=ConversationModelError)

    @staticmethod
    def _jwt_expiry(access_token: str) -> datetime | None:
        parts = access_token.split(".")
        if len(parts) != 3:
            return None
        try:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(payload))
            expires = decoded.get("exp") if isinstance(decoded, dict) else None
            if not isinstance(expires, (int, float)) or isinstance(expires, bool):
                return None
            return datetime.fromtimestamp(expires, tz=UTC)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    @staticmethod
    def _iter_sse_events(
        response: Iterable[bytes] | _CapturedEvents, label: str,
    ) -> Iterator[tuple[str | None, dict[str, Any]]]:
        if isinstance(response, _CapturedEvents):
            for _, kind, data in response.frames:
                if data is not None:
                    yield kind, data
            return
        for _, _, kind, data in _iter_sse_lines(response, label):
            if data is not None:
                yield kind, data

    @staticmethod
    def _parse_sse(
        response: Any, *, started_at: float | None = None, tools_disabled: bool = False
    ) -> Any:
        events = PydanticConversationModel._iter_sse_events(response, "conversation")
        return _parse_legacy_conversation_events(
            events, started_at=started_at, tools_disabled=tools_disabled
        )

    @staticmethod
    def _parse_research_sse(
        response: Any,
    ) -> tuple[str, tuple[ResearchSource, ...], tuple[ResearchSource, ...]]:
        from importlib import import_module

        def source_label(url: str, title: object, cited: bool) -> str:
            # Preserve urllib hostname handling and the existing label policy.
            label = title.strip() if isinstance(title, str) else ""
            if cited:
                if not label:
                    try:
                        label = urlparse(url).hostname or "Bron"
                    except ValueError:
                        label = "Bron"
                return label[:500]
            host = urlparse(url).hostname
            return label or host or "Bron"

        events = PydanticConversationModel._iter_sse_events(response, "research")
        text, cited, consulted = import_module("eva_text_rs").collect_research_events(
            events, source_label, ConversationModelError
        )
        cited_sources: list[ResearchSource] = []
        for url, title in cited.items():
            try:
                cited_sources.append(ResearchSource(title.strip(), url))
            except ValueError as error:
                from eva.adapters.model.contracts import ResearchCitationError
                raise ResearchCitationError("research citation URL is invalid") from error
        consulted_sources: list[ResearchSource] = []
        for url, title in consulted.items():
            try:
                consulted_sources.append(ResearchSource(title.strip(), url))
            except ValueError:
                continue
        return text, tuple(cited_sources), tuple(consulted_sources)

    @staticmethod
    def _cache_key(turn: ConversationTurn) -> str:
        return native_text().prompt_cache_key(turn)

    @staticmethod
    def _identity_instructions(identity: IdentityProfile) -> str:
        """Render the same trusted identity for conversation and background decisions."""
        selected = identity.identity_pack is not None and has_selected_style(
            os.getenv("EVA_MODEL_PROVIDER_DIRECTORY", "").strip(), _read_live_json_cached)
        return native_text().prompt_identity(identity, selected)

    def _instructions(
        self,
        identity: IdentityProfile,
        memory: PresenceMemory,
        recent_messages: tuple[RecentConversationMessage, ...],
        *,
        private_dialogue: bool = False,
        social_contact: bool = False, scene: str = "", greeting: bool = False,
        available_actions: tuple[str, ...] = (),
        completed_action: ConversationActionReceipt | None = None,
        self_context: tuple[str, ...] = (), compact: bool = False, sizes: dict | None = None,
        original_actions: tuple[str, ...] = (),
    ) -> str:
        if guest_turn(memory.recall):
            return guest_reply(identity.maximum_reply_words) + shared_tone(_read_live_json_cached)
        from eva.application.human_understanding import person_projection
        person_context, projected_ids = person_projection(memory)
        person_context.pop("contract", None)  # Internal schema identity is not the configured speaker's name.
        remembered = native_text().prompt_memory(memory, projected_ids)
        style_mirror_section = (
            f"Duurzame stijlspiegel (afgeleid; verse correcties gaan voor):\n{memory.style_mirror.strip()}\n\n"
            if memory.style_mirror is not None and memory.style_mirror.strip()
            else ""
        )
        recent = native_text().prompt_recent(recent_messages)
        if social_contact and private_dialogue:
            return social_reply(
                identity, identity_rules=self._identity_instructions(identity), live_style=_live_eva_profile_instructions(memory, scene or "contact"),
                style_mirror=style_mirror_section, recent=recent, remembered=remembered, preference_hint=memory.preference_hint,
                person_context=person_context, self_context=self_context, greeting=greeting)
        memories = render_memory(remembered, memory.recall.projection_version == DEFERRED_MEMORY_PROJECTION, private_dialogue)
        from eva.application.voice_context import current_voice_context, SPEAK_DESCRIPTOR
        voice = current_voice_context()
        identity_rules = self._identity_instructions(identity)
        direction = dialogue_direction(os.getenv("EVA_MODEL_PROVIDER_DIRECTORY", ""), _read_live_json_cached)
        prefix = native_text().prompt_intro(identity, identity_rules, direction, private_dialogue,
            voice, voice is not None and SPEAK_DESCRIPTOR.name in available_actions, compact,
            bool(person_context) or "record_human_understanding" in available_actions)
        # Memory-only rendering has no action or registered provider catalog.
        descriptors = self._conversation_tool_descriptors if completed_action is not None else {}
        action = native_text().prompt_action(completed_action, descriptors,
                                             available_actions, private_dialogue, compact)
        durable_self, devices, work = native_text().prompt_context(
            self_context, available_actions, compact, sizes is not None, original_actions)
        profile = _live_eva_profile_instructions(memory, scene)
        working_memory = _live_working_memory_instructions(memory)
        person = json.dumps(person_context, ensure_ascii=False, separators=(",", ":"))
        if sizes is not None:
            sizes.update(fixed=prefix.replace(identity_rules, "", 1), identity=identity_rules + profile,
                         working_memory=working_memory, history=recent, memory=memories + person + style_mirror_section,
                         task_policy=work + action, devices=devices)
        return (
            f"{prefix}{profile}{working_memory}{style_mirror_section}"
            f"Relevante herinneringen:\n{memories}\n\n"
            f"Jouw duurzame eigen toestand:\n{durable_self}\n\n"
            "Actuele brongebonden persoonscontext (alleen deze selectie; geen volledig profiel):\n"
            f"{person}\n\nRecente gesprekstijdlijn:\n{recent}{action}"
        )


def _report_prompt_sizes(blocks: dict, envelope: dict) -> None:
    """Fixed labels and local counts only. Never log text or identifiers."""
    try:
        tools = envelope["tools"]
        blocks.update(
            instructions=envelope["instructions"],
            tool_descriptions=canonical_json_bytes([t.get("description", "") for t in tools]).decode(),
            schemas=canonical_json_bytes([t.get("parameters", {}) for t in tools]).decode(),
            input=canonical_json_bytes(envelope["input"]).decode(),
            envelope=canonical_json_bytes(envelope).decode())
        tokenizer = _input_tokenizer()
        totals = {key: {"chars": len(value), "local_tokens": ordinary_length(tokenizer, value)}
                  for key, value in blocks.items()}
        logging.getLogger(__name__).info("conversation_prompt_sizes %s", json.dumps(totals, separators=(",", ":")))
    except (OSError, ValueError, TypeError, ConversationModelError):
        logging.getLogger(__name__).warning("conversation_prompt_sizes unavailable")


_read_live_json_cached = profile_reader(16, objects_only=True)
_TECH_HOUSEHOLD_RULE_PREFIXES = (
    "het kerngezin bestaat uitsluitend uit",
    "andere personen (buren, familie, bezoekers",
    "val het gezin niet lastig met losse",
    "niet overleggen maar direct doen:",
    "eigen omgeving:",
    "home assistant:",
    "koppelingen & kluis:",
    "zelfbouw & onderzoek",
    "los-het-zelf-op keten",
    "aide² zelfherstel",
    "eigen eva-modules",
    "volledige omgevingscontrole",
)


def _live_eva_profile_instructions(memory: PresenceMemory | None = None, scene: str = "") -> str:
    if guest_turn(getattr(memory, "recall", None)):
        return GUEST_INSTRUCTIONS + shared_tone(_read_live_json_cached)
    mp_raw = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
    if not mp_raw:
        return ""
    mp_dir = Path(mp_raw)
    from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir
    if is_guest_mode_active_in_mp_dir(mp_dir):
        return "Actieve gast-/visitegrens. Houd privézaken buiten gedeelde antwoorden. Karakterkern voor gasten geldt zonder privégegevens.\n" + shared_tone(_read_live_json_cached)
    if scene == "shared":
        return shared_tone(_read_live_json_cached, scene)
    source = _read_live_json_cached(mp_dir / PRIVATE_FILE)
    live_char = resolve_character(mp_dir, _read_live_json_cached, private=source or {})
    return native_text().prompt_profile(live_char, tone_examples(live_char.get("example_responses"), scene),
                                        personal_style(live_char, scene), _TECH_HOUSEHOLD_RULE_PREFIXES)


def _live_working_memory_instructions(memory: PresenceMemory) -> str:
    """Load Eva's bounded two-card Hermes Working Memory (`<0.1ms` mtime-cached) into the static prompt prefix."""
    mp_raw = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
    if not mp_raw:
        return ""
    try:
        from eva.operations.hermes_working_memory import render_prompt_prefix_working_memory

        recall = getattr(memory, "recall", None)
        principal_id = str(getattr(recall, "principal_id", "") or "")
        conv_id = str(getattr(recall, "conversation_id", "") or "")
        if conv_id.startswith("household:") or principal_id == "guest-room-visitor" or ":-" in conv_id:
            audience_kind = "household"
        else:
            audience_kind = str(getattr(getattr(recall, "audience", None), "kind", "") or "private_person")
        return render_prompt_prefix_working_memory(
            mp_dir=Path(mp_raw),
            principal_id=principal_id,
            audience_kind=audience_kind,
        )
    except Exception:
        return ""


def _source_matches_named_option(url: str, option: str) -> bool:
    """Admit only a source whose host or canonical repository names the option."""

    return native_text().prompt_source(url, option)


def _contains_foreign_script(text: str) -> bool:
    return native_text().prompt_script(text)


__all__ = [
    "PydanticConversationModel",
    "ConversationCredentialStatus",
    "ConversationModelError",
]


def _native_research_context() -> bool:
    from eva.application.initiative_execution import current_initiative
    from eva.application.background_execution import has_background_execution
    return current_initiative() is not None or has_background_execution()
