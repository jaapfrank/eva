"""Presentation groups for already-authorized deferred functions, not routing rules."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar


_DIRECT_HINTS: ContextVar[frozenset[str]] = ContextVar("direct_tool_hints", default=frozenset())


@contextmanager
def direct_tool_hints(names: frozenset[str]):
    """Share one phase's presentation across admission, Pydantic and provider projection."""
    token = _DIRECT_HINTS.set(names)
    try:
        yield
    finally:
        _DIRECT_HINTS.reset(token)


# Keep groups small and stable across different authorized subsets. Unknown
# extension functions retain their original individual namespace and description.
_GROUPS = (
    ("eva_work_start", "Start background research, digital tasks, or tool-free reasoning.",
     ("start_digital_work", "start_background_research", "start_delegated_work")),
    ("eva_work_control", "Find, inspect, correct, stop, or resume existing work.",
     ("list_delegated_work", "get_delegated_work", "search_delegated_work", "stop_delegated_work",
      "resume_delegated_work", "get_related_work", "stop_related_work", "revise_digital_work")),
    ("eva_work_schedule", "Schedule follow-up work and manage scheduled tasks or chains.",
     ("schedule_digital_work", "schedule_work_resume", "list_scheduled_work", "cancel_scheduled_work", "cancel_work_chain")),
    ("eva_initiatives", "Read Eva's own contributions, give feedback, stop initiatives, or adopt an interest.",
     ("list_own_initiatives", "get_own_initiative_result", "give_initiative_feedback", "stop_own_initiative", "adopt_personal_interest")),
    ("eva_documents", "Read, find, inspect, save, or edit workspace files and document checkpoints.",
     ("save_workspace_document", "read_workspace_document", "list_workspace_directory", "find_workspace_files",
      "inspect_workspace_file", "checkpoint_document_task", "convert_text_batch_to_markdown", "edit_text_file_with_focused_validation")),
    ("eva_projects", "Start, inspect, list, or stop document projects and prepared projects.",
     ("start_document_project", "get_document_project", "stop_document_project", "list_document_projects",
      "start_prepared_document_project", "get_prepared_document_project", "stop_prepared_document_project")),
    ("eva_project_templates", "Create workspace document projects from available templates.",
     ("workspace_create_document_project_1", "workspace_create_document_project_2", "workspace_create_document_project_dynamic")),
    ("eva_connections", "Connect services and discover or use their available tools.",
     ("connect_service", "manage_connected_services", "discover_connector_tools", "use_connector_tool")),
    ("eva_procedures", "Find, designate, resolve, or run learned reusable procedures.",
     ("designate_reusable_procedure", "list_reusable_procedures", "resolve_reusable_procedure", "run_reusable_procedure")),

)
def _presentation():
    from eva.providers.bundled import bundled_presentations
    modules = bundled_presentations()
    groups = (*_GROUPS, *(group for module in modules for group in module.TOOL_GROUPS))
    by_function = {}
    for namespace, description, names in groups:
        for name in names:
            if name in by_function:
                raise ValueError("provider presentation tool is duplicated")
            by_function[name] = (namespace, description)
    direct = frozenset(name for module in modules for name in module.DIRECT_ACTIONS)
    return by_function, direct


def presentation_rules():
    """One view of installed metadata and direct hints for the current phase."""
    groups, direct = _presentation()
    return groups, direct | _DIRECT_HINTS.get() | {
        "find_codex_sessions", "continue_codex_sessions", "discover_tools", "speak_and_continue",
        "search_public_info", "set_household_work_destination", "manage_holostage",
    }


def preference_for_turn(turn, memory, descriptors, available, completed, prior, history, deferred):
    from eva.application.background_execution import background_execution_namespace
    from eva.application.direct_contact import current_utterance
    from eva.application.guest_conversation import guest_turn
    from eva.application.voice_context import current_voice_context

    if (turn.audience.kind != "private_person" or turn.observation_binding is not None
            or guest_turn(turn) or guest_turn(memory.recall) or background_execution_namespace(turn) is not None):
        return None
    voice = current_voice_context()
    if voice is not None and voice.request_identity is not None:
        return None
    # Screen metadata and earlier utterances must not influence matching.
    # Only ordinary private text turns can carry a host-validated previous name.
    plain = voice is None and not any((turn.reply_context, turn.media_context, turn.project_id))
    return direct_candidates(current_utterance(turn.text), descriptors, available, completed, prior,
                             conversation_id=turn.conversation_id if voice is None else "",
                             history=history if plain else (), deferred=deferred,
                             private_voice=(voice is not None and not voice.active_work and not voice.known_results
                                            and turn.audience.principal_id == turn.principal_id
                                            and turn.conversation_id.startswith(("voice:", "dashboard:"))))


def direct_candidates(text, descriptors, available, completed, prior=(), *, conversation_id="",
                      history=(), deferred=(), private_voice=False):
    """Keep useful schemas visible only in this turn. Never schedule or replay a call."""
    from eva.adapters.local_tokenizer import native_text

    return frozenset(native_text().direct_tools(
        text, descriptors, available, completed, prior, conversation_id, history, deferred, private_voice,
    ))


def phase_catalog(names, discoverable, receipts, preferred, background, context, turn):
    """Match instructions to the tools visible in this phase without changing grants."""
    from eva.adapters.local_tokenizer import native_text
    from eva.providers.home_assistant_policy import visible_guidance

    from eva.application.direct_contact import current_utterance
    from eva.application.voice_context import current_voice_context

    plain = preferred is not None and not receipts and not background and current_voice_context() is None
    question = (current_utterance(turn.text) if plain and not
                (turn.reply_context or turn.media_context or turn.project_id) else None)
    offered, guidance = native_text().compact_catalog(
        names, discoverable, receipts, preferred, background=background, question=question)
    if guidance and not receipts and preferred is not None and not background:
        from eva.application.conversation_guidance import RESEARCH
        from eva.application.independent_work import DIGITAL_WORK_GUIDANCE
        from eva.application.skill_guidance import PUBLIC_CONNECTION_GUIDANCE, PRIVATE_LOGIN_GUIDANCE

        # Only exact host rules for hidden actions. Keep user text, grants and task state.
        rules = {"start_digital_work": DIGITAL_WORK_GUIDANCE, "start_background_research": RESEARCH,
                 "use_vault_service": PUBLIC_CONNECTION_GUIDANCE, "request_owner_connection": PRIVATE_LOGIN_GUIDANCE}
        skip = tuple(rule for name, rule in rules.items() if name in names and name not in offered)
        context = tuple(line for line in visible_guidance(context, offered) if line not in skip)
    return offered, guidance, context
