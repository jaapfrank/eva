"""Presentation groups for already-authorized deferred functions, not routing rules."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar


_DIRECT_HINTS: ContextVar[frozenset[str]] = ContextVar("direct_tool_hints", default=frozenset())


_BRIEF_TOOLS: ContextVar[tuple[object, frozenset[str]] | None] = ContextVar("brief_tools", default=None)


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


def catalog_question(turn, recent, completed, prior):
    """Expand only a closed reference for ranking, never for execution or journaling."""
    from dataclasses import replace
    from eva.adapters.local_tokenizer import native_text
    from eva.application.voice_context import current_voice_context

    if completed is not None or prior or current_voice_context() is not None:
        return turn
    question = native_text().knowledge_reference(turn, recent[-12:])
    return replace(turn, text=question) if question else turn


def preference_for_turn(turn, memory, descriptors, available, completed, prior, history, deferred):
    from eva.adapters.local_tokenizer import native_text
    from eva.application.voice_context import current_voice_context

    names = native_text().model_preference(
        turn, memory, descriptors, available, completed, prior, history, deferred, current_voice_context())
    return None if names is None else frozenset(names)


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
    from eva.application.voice_context import current_voice_context

    return native_text().model_catalog(
        names, discoverable, receipts, preferred, background, turn, current_voice_context() is not None, context)


# Only substitute the exact built-in definition reviewed for this text.
# A changed schema, warning, or extension under the same name stays verbatim.
_KNOWLEDGE_DESCRIPTIONS = {
    "stop_related_work": ("514f7be4710a4b409578377068afc3a62cfb243a6c0c363483c653a270712f1d",
        "Explicit owner request only. Stop a whole work chain by verified work_id. Check partial_stop and residual effects."),
    "revoke_website_permission": ("dfde64d8042fd3efaa2a0eeca656fcc0d765900d783f8dc745ededb725d47ab2",
        "Only on explicit private owner request with exact HTTPS URL from that request. No scheduling."),
    "cancel_work_chain": ("68b85a35859db55e13031bfe631a4988824496feccd11cbd8c30195bab0c0e08",
        "Owner request only. Stop scheduling chain by verified root schedule_id. Started effects may finish."),
    "cancel_scheduled_work": ("3cfa475b3f245ad2857a50e6b16d21101d3313ff44380d49211f5d78335d40d0",
        "Owner request only. Cancel one schedule including repeats by verified schedule_id. Check started jobs separately."),
    "stop_own_initiative": ("4ded357faff4a695d8d1924b3e7d78461fa901dccb9da5391f4cbe809f9662a8",
        "Owner stop request only, verified intent_id. For corrections use give_initiative_feedback instead. No rollback."),
    "stop_delegated_work": ("7151eeb21e192427c20e328f941125f70ce82884c53c1edeb54090d64937a98e",
        "Owner request only. Stop one task. An active call may finish."),
    "search_public_info": ("f78a54c5ad5c410b9a1c5459ac953e21669c15db7efc68e76360a78345354338",
        "Check uncertain public facts. Third person, no private data. Set answer_directly=true for a standalone lookup."),
}


def _brief_tool(tool):
    from hashlib import sha256
    from eva.contracts.canonical_json import canonical_json_bytes

    brief = _KNOWLEDGE_DESCRIPTIONS.get(tool["name"])
    if brief and sha256(canonical_json_bytes(tool)).hexdigest() == brief[0]:
        return dict(tool, description=brief[1])
    return tool


def knowledge_tools(model, catalog):
    """Keep model credentials on the original instance. Only presentation is scoped."""
    registered = model._conversation_tools
    names = frozenset(t["name"] for t in catalog if t["name"] in _KNOWLEDGE_DESCRIPTIONS
                      and registered.get(t["name"]) == t)
    _BRIEF_TOOLS.set((registered, names))
    return tuple(_brief_tool(t) if t["name"] in names else t for t in catalog)


def admission_registry(model):
    """Independently project the current registered tools for this request only."""
    registered = getattr(model, "_conversation_tools", {})
    brief = _BRIEF_TOOLS.get()
    if brief is None or brief[0] is not registered:
        return registered
    return {**registered, **{name: _brief_tool(registered[name]) for name in brief[1] if name in registered}}
