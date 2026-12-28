"""Fallback preparation for older or absent native libraries."""

import hashlib
import json
from typing import Any
from eva.application import conversation as core, conversation_guidance as guidance
from eva.application.cancellation import check_cancellation
from eva.application.conversation import (
    ConversationActionReceipt,
    ConversationConflict,
    ConversationModelUsage,
    GroundedReply,
    PresenceMemory,
    RecallCurrentFacts,
    _INITIAL_MEMORY_TIMING_LOG,
    _SILENT_COMPLETION_SUPPORTED,
    _needs_eager_personal_memory_recall,
    _text_items,
    action_timing,
    guest_turn,
)


def recall_query(ports: Any, query_text: str) -> RecallCurrentFacts:
    turn, memory_query_hints = ports.turn, ports.hints
    grounded_query = query_text
    if turn.observation_binding is not None:
        grounded_query = (
            f"{grounded_query}\n{turn.observation_binding.model_context}\n"
            "Zoek binnen exact deze gebonden foto en onderwerpregio naar "
            "eerdere correcties, identiteit en persoonsnaam."
        )
        if memory_query_hints:
            grounded_query += "\nGebonden retrieval-ankers: " + ", ".join(memory_query_hints)
    if turn.audience.kind == "household":
        scope = {"kind": "household", "household_id": turn.audience.household_id}
    elif turn.audience.kind == "telegram_group":
        scope = {"kind": "telegram_group", "group_chat_id": turn.audience.group_chat_id}
    else:
        scope = {"kind": "person", "principal_id": turn.principal_id}
        if turn.project_id is not None:
            scope.update(kind="person_project", project_id=turn.project_id)
        if turn.observation_binding is not None:
            scope["observation_binding_sha256"] = turn.observation_binding.binding_sha256
    return RecallCurrentFacts(
        recall_id=f"conversation:{turn.message_id}",
        installation_id=turn.installation_id,
        tenant_id=turn.tenant_id,
        principal_id=turn.principal_id,
        audience=turn.audience,
        conversation_id=turn.conversation_id,
        query_purpose="conversation_reply",
        requested_valid_at=turn.occurred_at,
        project_id=turn.project_id,
        scope=scope,
        subject_ids=(turn.principal_id,),
        query_text=grounded_query,
        maximum_facts=12,
    )


def recall_conversation(ports: Any, query_text: str, fast: bool) -> PresenceMemory:
    turn, self = ports.turn, ports.runtime
    query = recall_query(ports, query_text)
    if ports.guest:
        return ports.blank_memory(query)
    fast_recall = getattr(self._memory, "recall_for_presence_fast", None)
    recalled = (
        fast_recall(query)
        if fast and callable(fast_recall)
        else self._memory.recall_for_presence(query)
    )
    if not isinstance(recalled, PresenceMemory):
        raise ConversationConflict("invalid recall result")
    return self._bound_observation_memory(turn, recalled)


def conversation_requires_read(ports: Any, receipt: ConversationActionReceipt) -> bool:
    if getattr(ports.actions, "requires_bound_read", False) is not True:
        return False
    from eva.application.read_alternative import requires_read_grant

    return requires_read_grant(receipt)


def conversation_continuations(ports: Any, receipt: ConversationActionReceipt) -> tuple[str, ...]:
    actions, turn = ports.actions, ports.turn
    receipts, contact_model = ports.receipts, ports.contact
    selector = getattr(actions, "continuation_action_names", None)
    if receipt.call.name in {"find_codex_sessions", "continue_codex_sessions"}:
        if (
            receipt.call.name == "find_codex_sessions"
            and receipt.output.get("status") == "verified"
            and callable(selector)
            and selector(turn) == ("continue_codex_sessions",)
        ):
            return ("continue_codex_sessions",)
        return ()
    admitted_work = any(
        item.call.name
        in {
            "start_background_research",
            "start_digital_work",
            "start_delegated_work",
            "resume_delegated_work",
        }
        for item in (*receipts, receipt)
    )
    if admitted_work and (
        contact_model is not None
        or any(
            item.call.name in {"start_background_research", "start_digital_work"}
            for item in (*receipts, receipt)
        )
    ):
        # An admitted task may need owner-requested dependent planning.
        # Keep the worker asynchronous: never offer status polling or
        # more foreground execution after admission, including after
        # a schedule receipt or replay of an interrupted planning turn.
        if receipt.output.get("status") != "verified" or not callable(selector):
            return ()
        return tuple(
            name for name in _text_items(selector(turn)) if name == "schedule_digital_work"
        )
    if not callable(selector):
        return ()
    bound_read = conversation_requires_read(ports, receipt)
    if bound_read or receipt.output.get("status") != "verified":
        permits = getattr(actions, "can_continue_after", None)
        if not callable(permits) or permits(turn, receipt) is not True:
            return ()
        if bound_read:
            from eva.application.read_alternative import alternative_read

            choices = selector(turn)
            if turn.audience.kind != "private_person" or not isinstance(choices, tuple):
                return ()
            next_read = alternative_read(receipts, choices)
            return () if next_read is None else (next_read.name,)
    return _text_items(selector(turn))


def conversation_commentary(ports: Any, result, available_names, voice_bridge_offered):
    from eva.application.voice_context import SPEAK_AND_CONTINUE

    voice = ports.voice
    if (
        voice is None
        or not voice.allow_interim_speech
        or voice_bridge_offered
        or result.text_phase != "commentary"
    ):
        return available_names, voice_bridge_offered
    offered = voice.offer_commentary(result.text)
    if offered is None:
        return available_names, voice_bridge_offered
    voice_bridge_offered = True
    available_names = tuple(name for name in available_names if name != SPEAK_AND_CONTINUE)
    ports.context = (*ports.context, guidance.COMMENTARY + json.dumps(offered, ensure_ascii=False))
    # Delivery can observe a concurrent stop or revoked authority.
    # Recheck before the following real action/retrieval is admitted.
    ports.checkpoint()
    check_cancellation()
    return available_names, voice_bridge_offered


def prepare_conversation(ports: Any) -> GroundedReply:
    self, turn, recent_messages = ports.runtime, ports.turn, ports.recent
    checkpoint, total_usage = ports.checkpoint, ports.total_usage
    needs_read_grant, continuation_names = ports.needs_read_grant, ports.continuation
    receipts = ports.receipts
    is_ephemeral_guest = guest_turn(turn)
    actions = None if is_ephemeral_guest else self._actions
    if is_ephemeral_guest:
        recent_messages = ()
    hint_loader = getattr(actions, "memory_query_hints", None)
    memory_query_hints = _text_items(hint_loader(turn)) if callable(hint_loader) else ()
    from eva.application.initiative_execution import require_initiative_context

    initiative = require_initiative_context(turn)
    contact_model = self._contact_model if initiative is None else None

    ports.guest, ports.actions, ports.hints = is_ephemeral_guest, actions, memory_query_hints
    ports.recent, ports.initiative, ports.contact = recent_messages, initiative, contact_model
    checkpoint()
    completed = None if actions is None else actions.pending(turn)
    if completed is not None:
        if not isinstance(completed, ConversationActionReceipt):
            raise ConversationConflict("invalid pending action receipt")
        receipts.append(completed)
        recovered_ids = {completed.call.call_id}
        pending_step = getattr(actions, "pending_step", None)
        # Recover admitted steps before asking the model to choose again.
        while callable(pending_step):
            checkpoint()
            if needs_read_grant(completed) or completed.output.get("status") != "verified":
                permits = getattr(actions, "can_continue_after", None)
                if not callable(permits) or permits(turn, completed) is not True:
                    break
            recovered = pending_step(turn, step_index=len(receipts))
            if recovered is None:
                break
            if not isinstance(recovered, ConversationActionReceipt):
                raise ConversationConflict("recovered step returned an invalid receipt")
            if recovered.call.call_id in recovered_ids:
                raise ConversationConflict("conversation replay has duplicate call IDs")
            recovered_ids.add(recovered.call.call_id)
            receipts.append(recovered)
            completed = recovered
    from eva.application.voice_context import (
        current_voice_context,
        STOP_VOICE_WORK,
        SPEAK_AND_CONTINUE,
        VERIFY_VOICE,
    )

    voice = None if is_ephemeral_guest else current_voice_context()
    from eva.application.turn_recovery import recovered_admission

    if (
        voice is None
        and initiative is None
        and (
            text := recovered_admission(
                turn, receipts, actions, self._identity.maximum_reply_words, checkpoint
            )
        )
    ):
        return GroundedReply(
            turn.conversation_id,
            turn.message_id,
            text,
            (),
            turn.occurred_at,
            "eva:recovered-admission",
            model_usage=total_usage(),
        )
    preference = getattr(contact_model, "prefers_tool_free_contact", None)
    direct_contact = (
        not receipts
        and completed is None
        and voice is None
        and callable(preference)
        and preference(turn) is True
    )
    # Optional modules may reuse a retained interpretation. Pending work
    # always wins; the module still owns fresh resolution, durable dispatch
    # and independent proof. No lexical/provider routing lives here.
    reuse = getattr(actions, "reuse_verified_action", None)
    if (
        _SILENT_COMPLETION_SUPPORTED.get()
        and not receipts
        and not direct_contact
        and callable(reuse)
        and initiative is None
        and total_usage().measurement == "unmeasured"
    ):
        checkpoint()
        check_cancellation()
        reuse_started_at = core.monotonic()
        reused = reuse(turn)
        reuse_elapsed_ms = max(0, round((core.monotonic() - reuse_started_at) * 1000))
        checkpoint()
        check_cancellation()
        if reused is not None:
            if not isinstance(reused, ConversationActionReceipt):
                raise ConversationConflict("reused action returned an invalid receipt")
            receipts.append(reused)
            completed = reused
            cached_voice = voice
            if cached_voice is not None:
                cached_voice.event(
                    {
                        "type": "action_finished",
                        "name": reused.call.name,
                        "status": reused.output.get("status", "unknown"),
                    }
                )
            action_timing.completed(_INITIAL_MEMORY_TIMING_LOG, turn, reused, 1, reuse_elapsed_ms)
            eligible = getattr(actions, "silent_completion_allowed", None)
            if (
                reused.output.get("status") == "verified"
                and callable(eligible)
                and eligible(turn, tuple(receipts)) is True
            ):
                checkpoint()
                check_cancellation()
                return GroundedReply(
                    conversation_id=turn.conversation_id,
                    message_id=turn.message_id,
                    text="Opdracht uitgevoerd.",
                    response_mode="silent",
                    evidence_memory_ids=(),
                    generated_at=turn.occurred_at,
                    provider="eva:verified-reuse",
                    model_usage=ConversationModelUsage.measured(
                        model_attempts=0, tool_calls=0, input_tokens=0, output_tokens=0
                    ),
                )
    available_names: tuple[str, ...] = ()
    if actions is not None and not direct_contact:
        if completed is None:
            action_selector = getattr(actions, "available_action_names", None)
            available_names = (
                _text_items(action_selector(turn))
                if callable(action_selector)
                else actions.action_names
            )
        else:
            available_names = continuation_names(completed)

    preparation_started_at = core.monotonic()
    deferred = (
        contact_model is not None
        and not receipts
        and turn.observation_binding is None
        and not _needs_eager_personal_memory_recall(turn.text)
    )
    if is_ephemeral_guest:
        memory, self_context = ports.recall(turn.text, fast=True), ()
    elif deferred:
        query = recall_query(ports, turn.text)
        reader = getattr(self._memory, "read_contact_context", None)
        style = getattr(self._memory, "read_style_context", None)
        if callable(reader):
            if actions is not None and not direct_contact:
                memory, self_context = ports.parallel_context(ports.contact_memory, reader, query)
            else:
                memory, self_context = ports.contact_memory(reader, query), ()
        else:
            memory = ports.blank_memory(query, style(query) if callable(style) else None)
            self_context = () if actions is None or direct_contact else actions.active_context(turn)
    elif actions is None:
        memory, self_context = ports.initial_memory(), ()
    else:
        memory, self_context = ports.parallel_context(ports.initial_memory)
    ports.preparation_timing(preparation_started_at, deferred)
    check_cancellation()
    from eva.application.preference_feedback import current_cue
    from eva.application.voice_origin import origin_cue

    self_context = (*self_context, *origin_cue(turn), *current_cue(turn, recent_messages))
    if direct_contact:
        self_context = (*self_context, guidance.DIRECT)
    elif contact_model is not None:
        self_context = (*self_context, guidance.CONTACT)
    if "send_telegram_message" in available_names:
        self_context = (*self_context, guidance.TELEGRAM)
    elif "telegram" in turn.text.casefold():
        self_context = (*self_context, guidance.NO_TELEGRAM)
    if "use_vault_service" in available_names:
        from eva.application.skill_guidance import PUBLIC_CONNECTION_GUIDANCE

        self_context = (*self_context, PUBLIC_CONNECTION_GUIDANCE)
        if (
            voice is None
            and "schedule_digital_work" in available_names
            and "request_owner_connection" in available_names
            and turn.audience.kind == "private_person"
            and turn.conversation_id.startswith(("dashboard:", "telegram:"))
        ):
            from eva.application.skill_guidance import PRIVATE_LOGIN_GUIDANCE

            self_context = (*self_context, PRIVATE_LOGIN_GUIDANCE)
    from eva.application.skill_guidance import skill_instructions

    if voice is not None:
        self_context = skill_instructions(self_context, available_names, voice=True)
    if "start_digital_work" in available_names:
        from eva.application.independent_work import DIGITAL_WORK_GUIDANCE, group_guidance

        extra = group_guidance(turn) if voice is None and not receipts else ()
        self_context = (*self_context, *extra, DIGITAL_WORK_GUIDANCE)
    if "start_background_research" in available_names:
        self_context = (*self_context, guidance.RESEARCH)
    if available_names:
        self_context = (*self_context, guidance.FRESH)
    provider_instructions = getattr(actions, "conversation_instructions", None)
    if callable(provider_instructions) and not direct_contact:
        self_context = (*self_context, *_text_items(provider_instructions(turn, available_names)))
    if "search_public_info" in available_names:
        self_context = (*self_context, guidance.PUBLIC)
    if voice is not None:
        self_context = (*self_context, *voice.instructions())
        if voice.allow_interim_speech and not any(
            item.call.name == SPEAK_AND_CONTINUE for item in receipts
        ):
            available_names = (*available_names, SPEAK_AND_CONTINUE)
        if voice.request_identity is not None:
            available_names = (*available_names, VERIFY_VOICE)
        if voice.active_work:
            available_names = (*available_names, STOP_VOICE_WORK)
    if initiative is not None:
        self_context = (*self_context, initiative.instructions())
    from eva.application.tool_followthrough import ToolReview

    review = ToolReview.for_turn(
        turn, private=initiative is None and not is_ephemeral_guest, voice=voice
    )
    seen_call_ids = {item.call.call_id for item in receipts}
    voice_bridge_offered = any(item.call.name == SPEAK_AND_CONTINUE for item in receipts)

    ports.voice, ports.review, ports.direct = voice, review, direct_contact
    ports.memory, ports.context, ports.names = memory, self_context, available_names
    ports.completed, ports.seen, ports.bridge = completed, seen_call_ids, voice_bridge_offered
    from eva.application.conversation_cycle import run_model_cycle

    return run_model_cycle(ports)


def conversation_generate(
    ports: Any,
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
    from eva.application.voice_context import STOP_VOICE_WORK, SPEAK_AND_CONTINUE, VERIFY_VOICE

    model_journal, turn, actions = ports.model_journal, ports.turn, ports.actions
    receipts, review = ports.receipts, ports.review
    individual_requests = getattr(model, "journals_provider_requests", False) is True
    request_id = (
        None
        if model_journal is None or individual_requests
        else model_journal.begin_model_request(turn)
    )
    style_digest = (
        None
        if memory.style_mirror is None
        else hashlib.sha256(memory.style_mirror.encode("utf-8")).hexdigest()
    )
    if request_id is not None:
        core._record_model_memory_context(turn, model_journal, request_id, style_digest)
    guard_factory = getattr(actions, "reply_guard", None)
    reply_guard = (
        guard_factory(
            turn,
            tuple(
                item
                for item in receipts
                if item.call.name not in {STOP_VOICE_WORK, SPEAK_AND_CONTINUE, VERIFY_VOICE}
            ),
        )
        if callable(guard_factory)
        else None
    )
    blocked = (
        reply_guard is not None
        or repairing_input
        or review.listing
        or review.gap is not None
        or review.empty_lookup
    )
    generated, model_started_at = ports.invoke(
        model,
        memory,
        available_names,
        completed,
        advice,
        prior_actions,
        model_journal if individual_requests else None,
        style_digest,
        blocked,
    )
    if measurement is not None:
        measurement.advised(
            changed=changed,
            elapsed_ms=round((core.monotonic() - model_started_at) * 1000),
            usage=generated.usage,
        )
    ports.model_timing(generated, model_started_at)
    if model_journal is not None and request_id is not None:
        model_journal.complete_model_request(turn, request_id, generated.usage)
    ports.usages.append(generated.usage)
    ports.timings.append(generated.timing)
    return generated, reply_guard
