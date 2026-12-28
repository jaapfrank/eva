"""Request-local adapters for the preparation engine and the model cycle."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
import hashlib
from importlib import import_module
import json
from typing import Any, Literal

from eva.application import conversation as core
from eva.application.conversation import (
    ConversationConflict,
    ConversationModelTiming,
    ConversationModelUsage,
    DEFERRED_MEMORY_PROJECTION,
    GroundedReply,
    PresenceMemory,
    _INITIAL_MEMORY_TIMING_LOG,
    _TEXT_DELTA_SINK,
    _TEXT_DELTA_PARTS,
    observe_model_requests,
    stream_conversation_text,
)
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.memory import MemoryRecall


def _load():
    try:
        native = import_module("eva_dialogue_rs")
    except ModuleNotFoundError as error:
        if error.name != "eva_dialogue_rs":
            raise
    else:
        if native.INTERFACE_VERSION != 2:
            raise ImportError("Incompatible Eva dialogue library")
        version = getattr(native, "PREPARATION_VERSION", None)
        if version is not None:
            if version != 1 or getattr(native, "MODEL_CYCLE_VERSION", None) != 1:
                raise ImportError("Incompatible Eva conversation preparation")
            required = (
                "prepare_conversation",
                "run_model_cycle",
                "recall_conversation",
                "conversation_continuations",
                "conversation_requires_read",
                "conversation_commentary",
                "conversation_generate",
            )
            if any(not callable(getattr(native, name, None)) for name in required):
                raise ImportError("Incomplete Eva conversation preparation")
            return native
    return import_module("eva.application.conversation_preparation_compat")


engine = _load()


class TurnPorts:
    """One turn owns its callbacks, current evidence and request accounting."""

    __slots__ = (
        "backend",
        "runtime",
        "turn",
        "recent",
        "before_step",
        "model_journal",
        "actions",
        "voice",
        "review",
        "guest",
        "direct",
        "initiative",
        "contact",
        "names",
        "receipts",
        "memory",
        "completed",
        "seen",
        "bridge",
        "context",
        "usages",
        "timings",
        "hints",
    )

    def __init__(self, runtime, turn, recent, before_step, model_journal):
        self.backend = engine
        self.runtime, self.turn, self.recent = runtime, turn, recent
        self.before_step, self.model_journal = before_step, model_journal
        self.usages: list[ConversationModelUsage] = []
        self.timings: list[ConversationModelTiming] = []
        self.receipts: list[core.ConversationActionReceipt] = []
        self.actions: Any = None
        self.voice: Any = None
        self.context: tuple[str, ...] = ()
        self.guest = False
        self.review: Any = None

    def run(self) -> GroundedReply:
        return self.backend.prepare_conversation(self)

    def needs_read_grant(self, receipt):
        return self.backend.conversation_requires_read(self, receipt)

    def continuation(self, receipt):
        return self.backend.conversation_continuations(self, receipt)

    def commentary(self, result, names, offered):
        return self.backend.conversation_commentary(self, result, names, offered)

    def total_usage(self) -> ConversationModelUsage:
        return (
            self.model_journal.model_usage(self.turn)
            if self.model_journal is not None
            else ConversationModelUsage.aggregate(tuple(self.usages))
        )

    def checkpoint(self) -> None:
        usage = self.total_usage()
        if self.runtime._before_step is not None:
            self.runtime._before_step(self.turn, usage)
        if self.before_step is not None:
            self.before_step(self.turn, usage)

    def recall(self, query_text: str, *, fast: bool = False) -> PresenceMemory:
        return self.backend.recall_conversation(self, query_text, fast)

    def blank_memory(self, query, style_mirror=None):
        if style_mirror is not None and not isinstance(style_mirror, str):
            raise ConversationConflict("invalid style context")
        return PresenceMemory(
            MemoryRecall(
                schema_version=1,
                contract="MemoryRecall/v1",
                recall_id=query.recall_id,
                query_purpose=query.query_purpose,
                tenant_id=query.tenant_id,
                principal_id=query.principal_id,
                conversation_id=query.conversation_id,
                project_id=query.project_id,
                requested_valid_at=query.requested_valid_at,
                admitted_fact_ids_sha256=canonical_sha256([]),
                selected=[],
                excluded_reasons={},
                projection_version=DEFERRED_MEMORY_PROJECTION,
                scope_sha256=canonical_sha256(query.scope),
                created_at=self.turn.occurred_at,
            ),
            (),
            style_mirror,
        )

    def contact_memory(self, reader, query):
        current = reader(query)
        return replace(
            current,
            recall=current.recall.model_copy(
                update={
                    "projection_version": DEFERRED_MEMORY_PROJECTION,
                }
            ),
        )

    def parallel_context(self, load, *args):
        # The worker inherits cancellation and consent ContextVars. Always
        # join it, including when either of the two reads raises.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="eva-context") as preparation:
            future = preparation.submit(copy_context().run, self.actions.active_context, self.turn)
            return load(*args), future.result()

    def preparation_timing(self, start, deferred):
        _INITIAL_MEMORY_TIMING_LOG.info(
            "conversation_preparation_timing %s",
            json.dumps(
                {
                    "message_id_sha256": hashlib.sha256(self.turn.message_id.encode()).hexdigest(),
                    "elapsed_ms": round((core.monotonic() - start) * 1000),
                    "historical_recall_deferred": deferred,
                },
                separators=(",", ":"),
            ),
        )

    def initial_memory(self):
        memory_started_at = core.monotonic()
        memory_outcome = "failed"
        try:
            memory = self.recall(self.turn.text, fast=True)
            memory_outcome = "succeeded"
        finally:
            _INITIAL_MEMORY_TIMING_LOG.info(
                "conversation_initial_memory_timing %s",
                json.dumps(
                    {
                        "message_id_sha256": hashlib.sha256(
                            self.turn.message_id.encode()
                        ).hexdigest(),
                        "elapsed_ms": max(0, round((core.monotonic() - memory_started_at) * 1000)),
                        "outcome": memory_outcome,
                    },
                    separators=(",", ":"),
                ),
            )
        return memory

    def generate(
        self,
        model,
        memory,
        available_names,
        completed,
        advice,
        prior_actions,
        measurement,
        changed,
        repairing_input,
    ):
        return self.backend.conversation_generate(
            self,
            model,
            memory,
            available_names,
            completed,
            advice,
            prior_actions,
            measurement,
            changed,
            repairing_input,
        )

    def invoke(
        self,
        model,
        memory,
        available_names,
        completed,
        advice,
        prior_actions,
        observer,
        style_digest,
        blocked,
    ):
        """Unwind both request-local ContextVars even if the provider raises."""
        from eva.application.skill_guidance import skill_instructions

        turn, review, voice = self.turn, self.review, self.voice
        is_ephemeral_guest, recent_messages, self_context = self.guest, self.recent, self.context
        history = {"prior_actions": tuple(prior_actions)} if prior_actions else {}
        # Never publish provisional claims before the durable guard.
        with (
            observe_model_requests(turn, observer, style_mirror_sha256=style_digest),
            (
                stream_conversation_text(lambda _delta: None)
                if blocked
                else review.stream(_TEXT_DELTA_SINK, _TEXT_DELTA_PARTS, completed, available_names)
            ),
        ):
            model_started_at = core.monotonic()
            context_lines = (
                self_context
                if voice is not None
                else skill_instructions(self_context, available_names, voice=False)
            )
            generated = model.generate(
                replace(
                    turn,
                    observation_binding=None,
                    media_context=None,
                    reply_context=None,
                    media_context_sha256=None,
                    reply_context_sha256=None,
                )
                if is_ephemeral_guest
                else turn,
                self.runtime._identity,
                memory,
                recent_messages,
                available_actions=available_names,
                completed_action=completed,
                self_context=(*context_lines, *advice),
                **history,
            )
        return generated, model_started_at

    def model_timing(self, generated, model_started_at):
        turn, timings, receipts = self.turn, self.timings, self.receipts
        _INITIAL_MEMORY_TIMING_LOG.info(
            "conversation_model_phase_timing %s",
            json.dumps(
                {
                    "message_id_sha256": hashlib.sha256(turn.message_id.encode()).hexdigest(),
                    "phase_index": len(timings),
                    "receipt_count": len(receipts),
                    "elapsed_ms": round((core.monotonic() - model_started_at) * 1000),
                    "first_content_ms": generated.timing.first_content_ms,
                    "input_tokens": generated.usage.input_tokens,
                    "output_tokens": generated.usage.output_tokens,
                    "requested_action": generated.action_call is not None,
                },
                separators=(",", ":"),
            ),
        )

    def emit(self, text, provider, memory, mode: Literal["reply", "silent"] = "reply"):
        turn = self.turn
        return GroundedReply(
            conversation_id=turn.conversation_id,
            message_id=turn.message_id,
            text=text,
            provider=provider,
            response_mode=mode,
            evidence_memory_ids=tuple(item.fact_id for item in memory.recall.selected),
            generated_at=turn.occurred_at,
            model_usage=self.total_usage(),
            model_timing=ConversationModelTiming.aggregate(tuple(self.timings)),
        )
