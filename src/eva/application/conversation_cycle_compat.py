"""Compatibility loop for installations without a native model cycle."""

from dataclasses import replace
from typing import Any
from eva.application.conversation import (
    _first_action_receipt, _INITIAL_MEMORY_TIMING_LOG, _SILENT_COMPLETION_SUPPORTED, _bounded_reply_text,
    _human_input_rejection_text, ConversationConflict, ConversationModelResult,
    ConversationActionCall, ConversationActionReceipt, ConversationModelUsage,
    ConversationActionInputRejected, ConversationReadAlreadyFailed,
    ConversationClarificationRequired, DEFERRED_MEMORY_PROJECTION, GroundedReply,
    MEMORY_SEARCH_ACTION, action_timing, published_conversation_text_count,
)
from eva.application.cancellation import check_cancellation
from eva.application.background_execution import background_execution_namespace
from eva.application.turn_recovery import accepted_work
from eva.application.voice_context import STOP_VOICE_WORK, SPEAK_AND_CONTINUE, VERIFY_VOICE


def run_model_cycle(ports: Any) -> GroundedReply:
    from eva.application.conversation import monotonic
    self, turn, actions = ports.runtime, ports.turn, ports.actions
    voice, review, initiative = ports.voice, ports.review, ports.initiative
    is_ephemeral_guest, direct_contact = ports.guest, ports.direct
    contact_model, recent_messages = ports.contact, ports.recent
    available_names: tuple[str, ...] = ports.names
    receipts: list[ConversationActionReceipt] = ports.receipts
    memory: Any = ports.memory
    completed = ports.completed
    seen_call_ids, voice_bridge_offered = ports.seen, ports.bridge
    usages, timings = ports.usages, ports.timings
    generate_model, recall, initial_memory = ports.generate, ports.recall, ports.initial_memory
    checkpoint, continuation_names, emit = ports.checkpoint, ports.continuation, ports.emit
    needs_read_grant = ports.needs_read_grant
    memory_searched = False
    memory_receipt: ConversationActionReceipt | None = None
    memory_receipt_index = 0
    action_input_repaired = False
    input_rejection_prompt = ""

    def finish_reply(generated: ConversationModelResult, reply_guard: Any) -> GroundedReply:
        text = "" if generated.text is None else generated.text.strip()
        if not text:
            raise RuntimeError("conversation model returned an empty reply")
        text = _bounded_reply_text(text, self._identity.maximum_reply_words)
        if reply_guard is not None:
            if not callable(reply_guard):
                raise ConversationConflict("invalid final action guard")
            checked_text = reply_guard(text)
            if not isinstance(checked_text, str) or not checked_text.strip():
                raise ConversationConflict("invalid final action confirmation")
            text = checked_text
        return emit(text, generated.provider, memory)

    def next_step() -> GroundedReply | None:
        nonlocal available_names, memory, completed, voice_bridge_offered
        nonlocal memory_searched, memory_receipt, memory_receipt_index
        nonlocal action_input_repaired, input_rejection_prompt
        reply_guard = None
        silent = getattr(actions, "silent_completion_allowed", None)
        if (_SILENT_COMPLETION_SUPPORTED.get() and len(receipts) == 1
                and receipts[0].output.get("status") == "verified"
                and callable(silent)):
            checkpoint()
            check_cancellation()
            if silent(turn, tuple(receipts)) is True:
                checkpoint()
                check_cancellation()
                return emit("Opdracht uitgevoerd.", "eva:verified-action", memory, "silent")
        # A tool may already own a complete, sourced answer. Let the voice
        # layer phrase it, without another text-model round trip. This also
        # handles durable receipt replay, and never skips final authority.
        direct_reader = getattr(actions, "direct_voice_reply", None)
        guard_factory = getattr(actions, "reply_guard", None)
        if (voice is None and receipts and receipts[0].call.name == "start_digital_work"
                and "independent_slot" in receipts[0].output):
            from eva.application.independent_work import continue_group
            text = continue_group(turn, receipts, actions, checkpoint)
            reply_guard = guard_factory(turn, tuple(receipts)) if callable(guard_factory) else None
            if reply_guard is None:
                raise ConversationConflict("independent admissions require a publication guard")
            generated = ConversationModelResult(text, "eva:independent-admissions")
            return finish_reply(generated, reply_guard)
        if voice is not None and callable(direct_reader) and callable(guard_factory):
            checkpoint()
            direct = direct_reader(turn, tuple(receipts))
            if isinstance(direct, str) and direct.strip() and len(direct.split()) <= self._identity.maximum_reply_words:
                reply_guard = guard_factory(turn, tuple(receipts))
                if reply_guard is not None:
                    generated = ConversationModelResult(text=direct, provider="eva:verified-public-lookup")
                    _INITIAL_MEMORY_TIMING_LOG.info("conversation_direct_voice_reply receipt_count=%d", len(receipts))
                    return finish_reply(generated, reply_guard)
        if contact_model is not None:
            # Offer admitted background work instead of new synchronous
            # execution. Reapply after lookups; retained receipts are replayed
            # above, and routes without the corresponding worker stay intact.
            deferred_actions = set()
            if (completed is None or completed.call.name == "search_public_info") and "start_background_research" in available_names:
                deferred_actions.add("research_current_options")
            if any(item.call.name == "search_public_info" for item in receipts):
                deferred_actions.add("search_public_info")
            if "start_digital_work" in available_names:
                deferred_actions.add("run_reusable_procedure")
            available_names = tuple(name for name in available_names if name not in deferred_actions)
        checkpoint()
        check_cancellation()
        repairing_input = (completed is not None and completed.output.get("status") == "invalid_input"
                           and completed not in receipts and action_input_repaired)
        prior_actions = (receipts if repairing_input or (
            completed is not None and completed not in receipts) else receipts[:-1])
        if memory_receipt is not None and completed is not memory_receipt:
            # Retain retrieval in model history without counting it as a
            # durable work step. A later spoken update must not reopen search.
            prior_actions = list(prior_actions)
            prior_actions.insert(min(memory_receipt_index, len(prior_actions)), memory_receipt)
        guidance = review.instructions(completed, receipts)
        available_names = review.authorized(available_names)
        from eva.application.model_routing import contact_eligible
        advice, measurement = (self._outcome_advisor(turn, completed, recent_messages,
                                                   previous=receipts[-2] if len(receipts) > 1 else None)
                               if self._outcome_advisor and (completed is not None or recent_messages) else ((), None))
        advice = (*advice, *guidance)
        baseline_contact = contact_eligible(contact_model, actions, turn, completed, prior_actions, receipts)
        use_contact_model = not advice and baseline_contact
        model = contact_model if use_contact_model and contact_model is not None else self._model
        if not use_contact_model and memory.recall.projection_version == DEFERRED_MEMORY_PROJECTION:
            # A real work continuation still receives the existing memory
            # preparation; only the first contact choice was made earlier.
            memory = initial_memory()
            checkpoint()
            check_cancellation()
        from eva.application.turn_recovery import next_action, rejected_timer, timer_question
        alternative = next_action(turn, completed, receipts, available_names)
        selector = getattr(actions, "select_explicit_command", None)
        command_result = getattr(actions, "explicit_command_result", None)
        explicit = (selector(turn, available_names)
                    if alternative is None and not receipts and completed is None and not memory_searched
                    and not direct_contact and not is_ephemeral_guest and initiative is None
                    and callable(selector) and callable(command_result) and callable(guard_factory)
                    else None)
        if measurement is not None and (isinstance(explicit, ConversationActionCall)
                                         or alternative is not None
                                         or (completed is not None and rejected_timer(completed))):
            measurement.bypass()
        if isinstance(explicit, ConversationActionCall):
            generated = ConversationModelResult(None, "eva:direct-command", explicit)
        elif alternative is not None:
            generated = ConversationModelResult(None, "eva:authorized-alternative", alternative)
        elif completed is not None and rejected_timer(completed):
            generated = ConversationModelResult(timer_question(completed, available_names), "eva:work-planning")
            reply_guard = None
            return finish_reply(generated, reply_guard)
        else:
            generated, reply_guard = generate_model(
                model, memory, available_names, completed, advice, prior_actions, measurement,
                not guidance and baseline_contact and model is not contact_model, repairing_input,
            )
        call = generated.action_call
        if call is None:
            assessed = review.assess(generated, completed, receipts, available_names,
                                     published=published_conversation_text_count())
            if assessed is None:
                checkpoint()
                check_cancellation()
                if completed is None or (review.promised and review.promise_source is completed):
                    current_tools = continuation_names(completed) if completed is not None and receipts else None
                    available_names = review.revalidated(available_names, current_tools, actions, turn)
                    if not available_names:
                        generated = review.unavailable(generated)
                        return finish_reply(generated, reply_guard)
                else:
                    available_names = continuation_names(completed)
                return None
            generated = assessed
            if repairing_input and completed is not None:
                generated = replace(
                    generated,
                    text=_human_input_rejection_text(
                        completed.call, completed.output.get("invalid_fields"), input_rejection_prompt, receipts
                    ),
                )
            return finish_reply(generated, reply_guard)
        checkpoint()
        check_cancellation()
        if call.call_id in seen_call_ids:
            raise ConversationConflict("conversation model reused a completed call ID")
        seen_call_ids.add(call.call_id)
        if call.name == MEMORY_SEARCH_ACTION:
            if is_ephemeral_guest or direct_contact or memory_searched or any(item.call.name != SPEAK_AND_CONTINUE for item in receipts):
                raise RuntimeError("conversation memory search is unavailable")
            arguments = call.arguments
            query_text = arguments.get("query_text")
            if (set(arguments) != {"query_text"} or not isinstance(query_text, str)
                or not query_text.strip()
                or len(query_text.encode("utf-8")) > 1_024
            ):
                raise RuntimeError("conversation memory search request is invalid")
            available_names, voice_bridge_offered = ports.commentary(generated, available_names, voice_bridge_offered)
            expanded = recall(f"{turn.text}\nSemantische zoekconcepten: {query_text}")
            if expanded.confirmed_facts or memory.recall.projection_version == DEFERRED_MEMORY_PROJECTION:
                memory = expanded
            exchanges = (
                self._history_search(turn, query_text)
                if self._history_search is not None
                and turn.audience.kind == "private_person" and turn.project_id is None
                else ()
            )
            completed = ConversationActionReceipt(
                call=call, output={
                    "result_count": len(expanded.confirmed_facts),
                    "conversation_exchanges": [
                        {"occurred_at": item.occurred_at, "text": item.text}
                        for item in exchanges
                    ],
                    "history_search_scope": "bounded_retained_private_source_matches",
                },
            )
            memory_searched = True
            memory_receipt = completed
            memory_receipt_index = len(receipts)
            return None
        if voice is not None and call.name == VERIFY_VOICE and call.name in available_names:
            completed = voice.verify_identity(call)
            receipts.append(completed)
            available_names = tuple(name for name in available_names if name != VERIFY_VOICE)
            return None
        if voice is not None and call.name == SPEAK_AND_CONTINUE and call.name in available_names:
            completed = voice.speak_and_continue(call)
            voice_bridge_offered = True
            receipts.append(completed)
            available_names = tuple(name for name in available_names if name != SPEAK_AND_CONTINUE)
            return None
        if voice is not None and call.name == STOP_VOICE_WORK and call.name in available_names:
            completed = voice.stop_work(call)
            receipts.append(completed)
            # Keep the usual tools available to implement a corrected request.
            return None
        if actions is None or call.name not in available_names:
            raise RuntimeError("conversation model requested an unavailable action")
        if not review.allows(receipts, call):
            if review.retry_source():
                return None
            generated = review.unconfirmed(generated)
            return finish_reply(generated, reply_guard)
        if not call.name.startswith((
            "control_or_read_",
            "manage_holostage",
            "set_",
            "read_",
            "search_public_info",
            "create_",
        )):
            available_names, voice_bridge_offered = ports.commentary(generated, available_names, voice_bridge_offered)
        if voice is not None:
            voice.event({"type": "action_started", "name": call.name})
        action_started_at = monotonic()
        try:
            slot = sum(item.call.name not in {STOP_VOICE_WORK, SPEAK_AND_CONTINUE, VERIFY_VOICE} for item in receipts)
            if slot:
                execute_step = getattr(actions, "execute_step", None)
                if not callable(execute_step):
                    raise ConversationConflict("conversation continuation is unavailable")
                if alternative is not None and completed is not None and completed is receipts[-1] and not rejected_timer(completed):
                    from eva.application.read_alternative import recheck_alternative
                    recheck_alternative(actions, turn, receipts, call)
                check_cancellation()
                completed = execute_step(turn, call, step_index=slot)
                if not isinstance(completed, ConversationActionReceipt) or completed.call != call:
                    raise ConversationConflict("conversation step returned another call")
            else:
                check_cancellation()
                completed = _first_action_receipt(call, actions.execute(turn, call))
        except ConversationClarificationRequired as clarification:
            if isinstance(clarification, ConversationReadAlreadyFailed) and not action_input_repaired:
                action_input_repaired = True
                completed = ConversationActionReceipt(call, {"status": "read_already_failed",
                    "action_admitted": False, "instruction": clarification.instruction})
                return None
            if isinstance(clarification, ConversationActionInputRejected) and not action_input_repaired:
                action_input_repaired = True
                input_rejection_prompt = clarification.prompt
                completed = ConversationActionReceipt(call, {
                    "status": "invalid_input", "action_admitted": False,
                    "invalid_fields": list(clarification.fields), "reason": clarification.prompt,
                    "instruction": f"Call {call.name} again right now with corrected arguments matching reason and its schema. "
                        "Do not reply with plain text. This step did not start. Do not repeat earlier effects.",
                })
                return None
            text = (_human_input_rejection_text(call, clarification.fields, clarification.prompt, receipts)
                    if isinstance(clarification, ConversationActionInputRejected) else clarification.prompt)
            return emit(text, generated.provider, memory)
        if measurement is not None:
            measurement.result(call, completed)
        # A refused timer has no journal slot. Its replacement must occupy the
        # original slot so restart recovery finds the durable schedule first.
        if rejected_timer(completed):
            available_names = continuation_names(completed)
            return None
        receipts.append(completed)
        # Each admitted worker slot gets its own bounded correction for a
        # connector schema rejection. No retry budget for an attempted effect.
        if (repairing_input and voice is None and call.name == "use_connector_tool"
                and completed.output.get("status") == "verified"
                and background_execution_namespace(turn) is not None):
            action_input_repaired = False
        action_timing.completed(_INITIAL_MEMORY_TIMING_LOG, turn, completed, slot + 1,
            max(0, round((monotonic() - action_started_at) * 1000)), phase_index=max(0, len(timings) - 1))
        if voice is not None:
            voice.event({"type": "action_finished", "name": call.name,
                         "status": completed.output.get("status", "unknown")})
        from eva.application.outcome_learning import receipt_failures
        # The provider must attest the full sequence. A catalog lookup alone
        # never proves the requested result or permits skipping another goal.
        after_lookup = (len(receipts) == 2 and receipts[0].call.name == "discover_tools"
                        and voice is None and turn.audience.kind == "private_person")
        finish = getattr(actions, "discovered_read_result", None) if after_lookup else command_result
        if ((len(receipts) == 1 or after_lookup) and not memory_searched and not is_ephemeral_guest
                and initiative is None and callable(finish) and callable(guard_factory)
                and not needs_read_grant(completed) and not receipt_failures(completed)):
            checkpoint()
            check_cancellation()
            direct = finish(turn, tuple(receipts)) if after_lookup else finish(turn, completed)
            direct_guard = guard_factory(turn, tuple(receipts)) if direct else None
            if isinstance(direct, str) and direct.strip() and callable(direct_guard):
                reply_guard = direct_guard
                generated = ConversationModelResult(direct, "eva:direct-command" if explicit else generated.provider)
                if not usages:
                    usages.append(ConversationModelUsage.measured(
                        model_attempts=0, tool_calls=0, input_tokens=0, output_tokens=0))
                return finish_reply(generated, reply_guard)
        acceptance = accepted_work(completed)
        if acceptance is not None and callable(guard_factory):
            # The admitting model already drafted a natural acceptance.
            # Earlier lookup steps do not require another model reply.
            # Publish only after durable admission and the same
            # stop/authority guard used by the ordinary second-model reply.
            reply_guard = guard_factory(turn, tuple(receipts))
            if reply_guard is not None:
                generated = replace(generated, text=acceptance, action_call=None, text_phase=None)
                return finish_reply(generated, reply_guard)
        available_names = continuation_names(completed)
        if voice is not None and voice.active_work:
            available_names = (*available_names, STOP_VOICE_WORK)
        return None

    while True:
        reply = next_step()
        if reply is not None:
            return reply
