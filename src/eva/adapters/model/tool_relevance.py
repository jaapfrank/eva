"""Small, local presentation hints for the current authorized conversation catalog."""
from __future__ import annotations

from collections import Counter
import re
import unicodedata

from eva.application.outcome_learning import negative_fields, receipt_failures
from eva.application.tool_vocabulary import GENERAL_COMPANIONS, RecentToolHint, TOOL_PURPOSES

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

    native = native_text()
    if hasattr(native, "rank_tools") and type(catalog) is dict:
        return native.rank_tools(query, catalog, _PURPOSE_WORDS, _words, _MAX_DIRECT)
    return _rank_terms(query, catalog)


def _rank_terms(query, catalog):
    matches = {}
    primary: set[str] = set()
    for name, tool in catalog.items():
        title = query & _words(name)
        purpose = query.intersection(_PURPOSE_WORDS.get(name, ()))
        terms = title | purpose | (query & _words(tool.description))
        if terms:
            matches[name] = (title, terms, purpose)
            primary.update(purpose)
    # Only a declared purpose can override incidental description matches.
    # A word in a tool name alone need not describe the requested operation.
    frequency = Counter()
    for title, terms, purpose in matches.values():
        terms.difference_update(primary - title - purpose)
        frequency.update(terms)
    scores = {}
    for name, (title, terms, purpose) in matches.items():
        # A single common word should not cause an arbitrary alphabetical choice.
        if not terms:
            continue
        if len(terms) == 1 and not any(frequency[t] == 1 and (t in title or t in purpose or len(t) >= 5) for t in terms):
            continue
        scores[name] = (len(terms), len(title), -sum(frequency[t] for t in terms))
    if not scores:
        # A shared subject may have complementary readers and writers. Present
        # both documented choices, never an arbitrary match from help text.
        pair = [name for name, (_, _, purpose) in matches.items() if purpose]
        if len(pair) == 2 and matches[pair[0]][2] & matches[pair[1]][2]:
            return pair
    best = max(scores.values(), default=None)
    winners = [name for name, score in scores.items() if score == best]
    if len(winners) > _MAX_DIRECT:
        return []
    # Keep independent goals in view, even when one has more matching words.
    covered = set().union(*(matches[name][1] for name in winners))
    independent = [name for name in scores if name not in winners and
                   any(frequency[t] == 1 for t in matches[name][1] - covered)]
    return winners + independent if len(winners) + len(independent) <= _MAX_DIRECT else winners


def _verified(receipt):
    output = receipt.output
    return (output.get("status") == "verified" and not output.get("recoverable_read_error")
            and not negative_fields(output) and not receipt_failures(receipt))


def _fresh(text, catalog, completed):
    if completed is not None and completed.call.name == "discover_tools":
        output = completed.output
        result = output.get("result", output)
        if (not isinstance(result, dict) or negative_fields(result)
                or ("status" in output and not _verified(completed))):
            return []
        query = completed.call.arguments.get("query")
        if isinstance(query, str) and query.strip():
            local = _rank(query, catalog)
            if local:
                return local
            rows = result.get("tools")
            # A static search may match only a filler word. A short specialist
            # guide can supply vocabulary absent in the registered description.
            terms = _words(query)
            if terms and isinstance(rows, list) and len(rows) <= _MAX_DIRECT:
                guided = [row["name"] for row in rows if isinstance(row, dict)
                          and isinstance(row.get("name"), str) and row["name"] in catalog
                          and isinstance(row.get("guide_nl"), str)
                          and terms.intersection(_words(row["guide_nl"]))]
                if guided:
                    return guided
    elif (completed is not None and completed.call.name != "search_personal_memory"
          and not _verified(completed)):
        return []
    return _rank(text, catalog)


def _specialist(text: str, catalog, deferred) -> list[str]:
    """Break a presentation gap using declared operations, never provider output or arguments."""
    terms = _words(text)
    if not terms:
        return []
    matches: dict[str, tuple[int, int]] = {}
    for name in deferred:
        if name not in catalog or name in _SEARCH:
            continue
        fields = catalog[name].input_schema.get("properties", {})
        if not isinstance(fields, dict):
            continue
        purpose = _PURPOSE_WORDS.get(name, set())
        words = set(purpose)
        for key in ("action", "actie", "operation"):
            field = fields.get(key)
            options = field.get("enum") if isinstance(field, dict) else None
            if not isinstance(options, list):
                continue
            for option in options:
                if isinstance(option, str):
                    words.update(_words(option))
        # One distinctive operation term can be enough (including a plural).
        overlap = {w for w in words if len(w) >= 5 and (w in terms or w + "s" in terms)}
        if overlap:
            matches[name] = (len(overlap), len(overlap & purpose))
    best = max(matches.values(), default=(0, 0))
    winners = [name for name, n in matches.items() if n == best]
    return winners if len(winners) == 1 else []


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
    catalog = {name: descriptors[name] for name in available
               if name in descriptors and name != "discover_tools"}
    if not catalog:
        return frozenset()
    # Dynamic skills are not separate provider functions. Keep their authorized
    # entry point visible for lookup, testing and correction, including on resume.
    builder = "build_and_run_capability"
    private_chat = (conversation_id.startswith(("dashboard:", "telegram:"))
                    and not conversation_id.startswith("telegram:-"))
    pinned = (builder,) if (private_chat or private_voice) and catalog.pop(builder, None) is not None else ()
    recent = []
    # The latest receipt wins. A failure supersedes earlier success even if
    # the original request would independently rank that same function highly.
    for receipt in reversed((*prior, completed)):
        if receipt is not None and catalog.pop(receipt.call.name, None) is not None and _verified(receipt):
            recent.append(receipt.call.name)
    fresh = _fresh(text, catalog, completed) if catalog else []
    if completed is None and not prior:
        if private_chat and len(fresh) < _MAX_DIRECT:
            hints = [item.name for item in history if type(item) is RecentToolHint]
            if len(hints) == 1 and hints[0] in catalog and hints[0] not in _SEARCH:
                # A word match may be a different tool. Retain the proven
                # specialist alongside it, without replaying prior arguments.
                fresh = list(dict.fromkeys([*fresh, *hints]))
        if not fresh:
            fresh = _specialist(text, catalog, deferred)
    # A provider may expose a general service next to its everyday actions.
    # Do not let a successful first read hide the available continuation.
    if (not fresh and completed is not None and completed.call.name in recent
            and completed.call.arguments.get("operation") == "read_status"):
        companions = [tool for primary, tool in GENERAL_COMPANIONS.items()
                      if primary == completed.call.name and tool in catalog and tool in deferred]
        if len(companions) == 1:
            fresh = companions
    # Reserve room for a different remaining goal while retaining verified tools.
    keep = recent[:_MAX_DIRECT - bool(fresh)]
    return frozenset((*pinned, *(keep + fresh)[:_MAX_DIRECT]))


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
