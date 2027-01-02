"""Presentation groups for already-authorized deferred functions, not routing rules."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

_DIRECT_HINTS: ContextVar[frozenset[str]] = ContextVar("direct_tool_hints", default=frozenset())
_HOUSEHOLD_ACTIONS = frozenset({"beheer_gezinsbord"})


_BRIEF_TOOLS: ContextVar[tuple[object, frozenset[str], bool] | None] = ContextVar("brief_tools", default=None)


@contextmanager
def direct_tool_hints(names: frozenset[str]):
    """Share one phase's presentation across admission, Pydantic and provider projection."""
    token = _DIRECT_HINTS.set(names)
    brief = _BRIEF_TOOLS.set(None)
    try:
        yield
    finally:
        _BRIEF_TOOLS.reset(brief)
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
    from eva.adapters.local_tokenizer import native_text
    from eva.providers.bundled import bundled_presentations

    return native_text().model_presentation(_GROUPS, bundled_presentations())


def presentation_rules():
    """One view of installed metadata and direct hints for the current phase."""
    groups, direct = _presentation()
    return groups, direct | _HOUSEHOLD_ACTIONS | _DIRECT_HINTS.get() | {
        "find_codex_sessions", "continue_codex_sessions", "discover_tools", "speak_and_continue",
        "search_public_info", "set_household_work_destination", "manage_holostage",
    }


def catalog_question(turn, recent, completed, prior):
    """Expand only a closed reference for ranking, never for execution or journaling."""
    from dataclasses import replace

    from eva.adapters.local_tokenizer import native_text
    from eva.application.voice_context import current_voice_context

    if completed is not None or prior or current_voice_context() is not None:
        return turn
    if turn.conversation_id.startswith("dashboard:"):
        from eva.application.direct_contact import after_unbound_turn, routing_text

        words = routing_text(turn.text)
        if words != turn.text:
            if after_unbound_turn(turn.text):
                return replace(turn, text=words)
            turn = replace(turn, text=words)
    question = native_text().knowledge_reference(turn, recent[-12:])
    return replace(turn, text=question) if question else turn


def preference_for_turn(turn, memory, descriptors, available, completed, prior, history, deferred):
    from eva.adapters.local_tokenizer import native_text
    from eva.application.voice_context import current_voice_context

    names, model_choice = native_text().model_preference(
        turn, memory, descriptors, available, completed, prior, history, deferred, current_voice_context())
    if model_choice and completed is not None and completed.call.name == "discover_tools":
        # Rank the model's explicit search against the current registry, even
        # when the static index was empty. Never rank the user's sentence here.
        names = native_text().direct_tools("", descriptors, available, completed, (), "", (), deferred, False)
    return (None if names is None else frozenset(names)), model_choice


def direct_candidates(text, descriptors, available, completed, prior=(), *, conversation_id="",
                      history=(), deferred=(), private_voice=False):
    """Keep useful schemas visible only in this turn. Never schedule or replay a call."""
    from eva.adapters.local_tokenizer import native_text

    return frozenset(native_text().direct_tools(
        text, descriptors, available, completed, prior, conversation_id, history, deferred, private_voice,
    ))


def phase_catalog(names, discoverable, receipts, preferred, background, context, turn, *,
                  model_choice=False, with_followup=False):
    """Match instructions to the tools visible in this phase without changing grants."""
    from eva.adapters.local_tokenizer import native_text
    from eva.application.voice_context import current_voice_context

    if model_choice and preferred is not None and not background:
        from eva.providers.bundled import bundled_presentations

        # Keep the household entry points callable even without provider tool search.
        # A follow-up already retains the verified tool and its current schema.
        providers = bundled_presentations()
        if not receipts:
            opening = _HOUSEHOLD_ACTIONS.union(*(getattr(module, "OPENING_ACTIONS", ()) for module in providers))
            preferred = preferred | opening.intersection(names)
    else:
        providers = ()
    offered, guidance, *rest = native_text().model_catalog(
        names, discoverable, receipts, preferred, background, turn, current_voice_context() is not None,
        context, model_choice, with_followup=with_followup)
    for module in providers:
        if source := getattr(module, "source_guidance", None):
            guidance += source(turn, offered)
    return (offered, guidance, *rest)


def brief_tools(model, catalog, *, knowledge):
    """Project exact registered definitions for only this authenticated phase."""
    from eva.adapters.local_tokenizer import native_text

    registered = model._conversation_tools
    tools, names = native_text().model_brief_tools(registered, catalog, knowledge)
    _BRIEF_TOOLS.set((registered, names, knowledge) if names else None)
    return tools


def admission_registry(model):
    """Independently project the current registered tools for this request only."""
    from eva.adapters.local_tokenizer import native_text

    registered = getattr(model, "_conversation_tools", {})
    brief = _BRIEF_TOOLS.get()
    if brief is None or brief[0] is not registered:
        return registered
    return native_text().model_brief_registry(registered, brief[1], brief[2])
