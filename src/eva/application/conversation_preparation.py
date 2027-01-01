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


def _load():
    native = import_module("eva_dialogue_rs")
    if native.INTERFACE_VERSION != 2:
        raise ImportError("Incompatible Eva dialogue library")
    if getattr(native, "PREPARATION_VERSION", None) != 1 or getattr(native, "MODEL_CYCLE_VERSION", None) != 1:
        raise ImportError("Incompatible Eva conversation preparation")
    required = (
        "prepare_conversation",
        "recall_conversation",
    )
    if getattr(native, "DIRECT_CYCLE_VERSION", None) != 2 or any(
        not callable(getattr(native, name, None)) for name in required
    ):
        raise ImportError("Incomplete Eva conversation preparation")
    return native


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
        "receipts",
        "completed",
        "seen",
        "context",
        "usages",
        "_direct_bypass",
        "_phase_usage",
        "_message_id_sha256",
        "_context_timings",
        "timings",
        "hints",
    )

    def __init__(self, runtime, turn, recent, before_step, model_journal):
        self.backend = engine
        self.runtime, self.turn, self.recent = runtime, turn, recent
        self.before_step, self.model_journal = before_step, model_journal
        self.usages: list[ConversationModelUsage] = []
        self._direct_bypass = False
        self._phase_usage = None
        self._context_timings: dict[str, int] = {}
        self._message_id_sha256 = hashlib.sha256(turn.message_id.encode()).hexdigest()
        self.timings: list[ConversationModelTiming] = []
        self.receipts: list[core.ConversationActionReceipt] = []
        self.actions: Any = None
        self.voice: Any = None
        self.context: tuple[str, ...] = ()
        self.guest = False
        self.review: Any = None

    def run(self) -> GroundedReply:
        return self.backend.prepare_conversation(self)

    def total_usage(self) -> ConversationModelUsage:
        # Reuse a checkpoint only until the next generation or action. Final
        # replies and recovery always request the current durable measurement.
        if self.model_journal is None:
            return ConversationModelUsage.aggregate(tuple(self.usages))
        if self._direct_bypass and len(self.usages) == 1:
            # Empty and unmeasured are different. Only a journal that explicitly
            # distinguishes them can certify that no earlier attempt exists.
            lookup = getattr(type(self.model_journal), "model_usage_if_recorded", None)
            if callable(lookup):
                recorded = lookup(self.model_journal, self.turn)
                if recorded is None:
                    return self.usages[0]
                if isinstance(recorded, ConversationModelUsage):
                    return recorded
        return self.model_journal.model_usage(self.turn)

    def checkpoint(self) -> None:
        if self.runtime._before_step is None and self.before_step is None:
            return
        phase = len(self.usages), len(self.receipts)
        if self._phase_usage is None or self._phase_usage[0] != phase:
            self._phase_usage = phase, self.total_usage()
        usage = self._phase_usage[1]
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
            query.build_recall(
                projection_version=DEFERRED_MEMORY_PROJECTION, created_at=self.turn.occurred_at
            ),
            (),
            style_mirror,
        )

    def _time_context(self, field, read, arg):
        started = core.monotonic()
        result = read(arg)
        self._context_timings[field] = max(0, round((core.monotonic() - started) * 1000))
        return result

    def contact_memory(self, reader, query):
        current = self._time_context("contact_memory_ms", reader, query)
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
            future = preparation.submit(copy_context().run, self._time_context,
                "active_context_ms", self.actions.active_context, self.turn)
            return load(*args), future.result()

    def preparation_timing(self, start, deferred):
        _INITIAL_MEMORY_TIMING_LOG.info(
            "conversation_preparation_timing %s",
            json.dumps(
                {
                    "message_id_sha256": self._message_id_sha256,
                    "elapsed_ms": round((core.monotonic() - start) * 1000),
                    "historical_recall_deferred": deferred,
                    **self._context_timings,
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
                        "message_id_sha256": self._message_id_sha256,
                        "elapsed_ms": max(0, round((core.monotonic() - memory_started_at) * 1000)),
                        "outcome": memory_outcome,
                    },
                    separators=(",", ":"),
                ),
            )
        return memory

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
        effort=None,
    ):
        """Keep the request-local scopes bounded to this provider call."""
        from eva.application.model_routing import scoped_effort
        from eva.application.skill_guidance import skill_instructions

        turn, review, voice = self.turn, self.review, self.voice
        is_ephemeral_guest, recent_messages, self_context = self.guest, self.recent, self.context
        history = {"prior_actions": tuple(prior_actions)} if prior_actions else {}
        # Never publish provisional claims before the durable guard.
        with (
            scoped_effort(turn, completed, prior_actions, effort),
            observe_model_requests(turn, observer, style_mirror_sha256=style_digest),
            (
                stream_conversation_text(lambda _delta: None)
                if blocked
                else review.stream(_TEXT_DELTA_SINK, _TEXT_DELTA_PARTS, available_names)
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
        timings, receipts = self.timings, self.receipts
        _INITIAL_MEMORY_TIMING_LOG.info(
            "conversation_model_phase_timing %s",
            json.dumps(
                {
                    "message_id_sha256": self._message_id_sha256,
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
