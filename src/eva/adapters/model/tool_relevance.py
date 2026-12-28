"""Small, local presentation hints for the current authorized conversation catalog."""
from __future__ import annotations

import re
import unicodedata

from eva.application.outcome_learning import negative_fields, receipt_failures
from eva.application.tool_vocabulary import TOOL_PURPOSES

# These describe the request itself more often than its subject. A generic
# instruction such as "bekijk" must not surface a tool solely by coincidence.
_GENERIC = frozenset("""
    aan actie alle alles ander andere bekijk bekijken ben bij binnen deze doen door een eerst eigen even
    geef geven graag gaat gedaan gebruik gebruiken geen hebben helpen het hier iets informatie kan kijken
    komen kunt kunnen laat laten lees lezen maken meer mijn moet morgen naar niet nieuwe over precies
    public request resultaat staan status taak taken tool tools toon van vandaag veel verder voor vraag
    wanneer welke werk werken willen worden zelf zien zoek zoeken actuele eerst automatisch bestaande
    bepaalde controleer gebruik geven gekoppelde invoer kies lijst manier nodig passende terug
    relevante enkele beheer zonder beperkte eigen eerder
    about action check could current data from help list make please read show task that this what when
    where which with work would your
""".split())
_MAX_DIRECT = 3
_CONNECTOR_DISCOVERY_ACTIONS = frozenset({
    "connect_service", "discover_connector_tools",
    "manage_connected_services", "use_connector_tool",
})
_SEARCH = _CONNECTOR_DISCOVERY_ACTIONS | {"discover_tools"}


def _words(text):
    folded = unicodedata.normalize("NFKD", text.casefold())
    tokens = re.findall(r"[^\W_]+", "".join(c for c in folded if not unicodedata.combining(c)))
    return {t for t in tokens if len(t) >= 4 and not t.isdecimal()} - _GENERIC


# Keep only static help text here. No user request or connector data is cached.
_PURPOSE_WORDS = {name: _words(purpose) for name, purpose in TOOL_PURPOSES.items()}


def _rank(text, catalog):
    """Prefer exact identifiers, then distinctive matches in trusted names and descriptions."""
    identifiers = set(re.findall(r"[\w-]+", text.casefold()))
    exact = [name for name in catalog if name.casefold() in identifiers]
    if exact:
        return exact
    query = _words(text)
    if not query:
        return []
    from eva.adapters.local_tokenizer import native_text

    # PyO3 takes a concrete dict. Preserve a caller's ordered mapping view.
    tools = catalog if type(catalog) is dict else dict(catalog.items())
    return native_text().rank_tools(query, tools, _PURPOSE_WORDS, _words, _MAX_DIRECT)


def _verified(receipt):
    output = receipt.output
    return (output.get("status") == "verified" and not output.get("recoverable_read_error")
            and not negative_fields(output) and not receipt_failures(receipt))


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


def compact_catalog(available_actions, discoverable, receipts, preferred):
    """Hide duplicates until discovery, keeping each authorized specialist searchable afterwards."""
    deferred_names = discoverable.intersection(available_actions) - _SEARCH
    if (not deferred_names or any(r.call.name in _SEARCH for r in receipts)
            or ("discover_tools" not in available_actions
                and not _CONNECTOR_DISCOVERY_ACTIONS.issubset(available_actions))):
        return available_actions, ""
    hidden = deferred_names.difference(preferred or ())
    offered = tuple(name for name in available_actions if name not in hidden)
    instructions = ""
    if "discover_tools" in available_actions:
        instructions += (
            "\nUse a suitable offered tool directly. If its schema is hidden, call discover_tools "
            "with its exact name or a few task keywords. Then check the expanded tools, even "
            "if the search is empty. A match never grants permission. Only use offered actions. "
        )
        if preferred is None:
            instructions += "Deferred names include " + ", ".join(sorted(deferred_names)[:24]) + ". "
        elif preferred:
            instructions += "Relevant offered tools include " + ", ".join(sorted(preferred)) + ". "
    if _CONNECTOR_DISCOVERY_ACTIONS.issubset(available_actions):
        instructions += (
            "\nConnector discovery is optional, not a startup check. For an unidentified MCP "
            "connector, use manage_connected_services status and "
            "discover_connector_tools, then use_connector_tool. Full MCP tool schemas are available "
            "through discovery. A missing MCP entry does not establish missing access. "
        )
    instructions += (
        "Check relevant current provider sources before declaring access missing. An existing "
        "indirect connection may suffice. A remembered failure is not current evidence. "
        "For ordinary social conversation, answer directly without checking tools or resuming work."
    )
    return offered, instructions
