"""Resolve only the sessions explicitly requested in this owner turn, never a saved list."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PureWindowsPath
import re
import unicodedata

from eva.adapters.connectors.codex_catalog import Catalog
from eva.application.conversation import ConversationTurn
from eva.application.voice_context import current_voice_context
from eva.contracts.canonical_json import canonical_sha256


@dataclass(frozen=True)
class Binding:
    project_id: str
    thread_id: str = field(repr=False)
    cwd: str = field(repr=False)
    name: str


def _words(text):
    value = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in value if not unicodedata.combining(c))))


def mentions_codex(text: str) -> bool:
    return bool(re.search(r"\bcodex(?:sessies?|gesprek(?:ken)?|chats?|project(?:en)?)?\b", text, re.I))


def private_codex_request(turn: ConversationTurn) -> bool:
    return (turn.audience.kind == "private_person" and turn.audience.principal_id == turn.principal_id
            and turn.conversation_id.startswith(("dashboard:", "telegram:"))
            and current_voice_context() is None and mentions_codex(turn.text))


def direct(turn: ConversationTurn) -> bool:
    return (private_codex_request(turn) and not any(value is not None for value in (
                turn.project_id, turn.observation_binding, turn.media_context, turn.media_context_sha256,
                turn.reply_context, turn.reply_context_sha256))
            and turn.text.strip().casefold() != "/codex")


# This gate authorizes a new turn, independently of what the model might propose.
_BLOCKED = re.compile(
    r"\b(?:niet|geen|nooit|niets|niks|stop|stoppen|annuleer|pauzeer|wacht|zonder|ho|"
    r"no|not|never|don t|cancel|pause|demo|voorbeeld|example|dry run|simuleer|simulatie|"
    r"status|voortgang|uitleg|misschien|eventueel|straks|later|morgen|als|zodra|stel|kunnen|"
    r"kan|kunt|mag|zou|hoe|waarom|welke|wat|alle|alles|iedere|elk|allemaal|all|every|if|unless|instead|of)\b")
_START = re.compile(r"^(?:(?:he |hey )?eva )?(?:ga|werk|pak|hervat|vervolg|start|begin|"
                    r"resume|continue|open en hervat)\b")


def execution_text(turn: ConversationTurn) -> str | None:
    raw = turn.text
    if (not direct(turn) or not raw.isprintable() or raw.strip() != raw or len(raw.encode()) > 8192
            or any(c in raw for c in ('?', '“', '”', '«', '»', '>', chr(34), chr(96)))):
        return None
    if raw.startswith("/codex "):
        name, _, raw = raw[7:].partition(" ")
        if (not name or not raw or not raw[0].isalpha() or mentions_codex(raw)
                or _words(raw) in ("test", "opdracht", "instructie", "taak", "todo")):
            return None
    elif (not _START.search(_words(raw)) or
          not re.search(r"\b(?:door|verder|hervat|vervolg|continue|resume|verdergaan|oppakken)\b", _words(raw))):
        return None
    if _BLOCKED.search(_words(turn.text)):
        return None
    return raw


def _ref(turn, session):
    return "c" + canonical_sha256([turn.tenant_id, turn.installation_id,
        turn.principal_id, session.thread_id, session.cwd, session.project_id])[:10]


_PRIVATE = re.compile(
    r"(?i)(?:[a-z]:[\\/]|[/\\]{2}|/home/|/users/|@|(?:sk|ghp|github_pat)[_-]\S{10,}|"
    r"\b[0-9a-f]{8}-[0-9a-f-]{27}\b|(?:token|secret|password|wachtwoord|api[_ -]?key)\s*[:=])")


def _safe(value: str, limit: int) -> str:
    return "" if _PRIVATE.search(value) else value[:limit]


def _label(session):
    return (_safe(session.project_name or "", 80) or _safe(PureWindowsPath(session.cwd).name, 80)
            or "Codex")


def _matches(phrase, query):
    label = _words(phrase)
    return bool(label and label not in {
                    "codex", "project", "projecten", "werk", "verder", "sessie", "ga", "door", "doorwerken",
                    "in", "de", "het", "een", "en", "van", "met", "nu", "aan", "te", "hervat", "vervolg",
                    "doe", "start", "taak", "controleer", "gesprek", "mijn", "resume", "continue", "chat"}
                and f" {label} " in f" {query} ")


def _targets(query, entries, *, command):
    # A missing reference cannot silently fall back to a name from the rest of the task.
    refs = set(re.findall(r"\bc[a-f0-9]{10}\b", query))
    if refs and not refs <= entries.keys():
        return set(), True
    labels = {key: {key} for key in refs}
    for ref, row in entries.items():
        if refs:
            break
        for value in (PureWindowsPath(row.cwd).name, row.title, row.project_name or ""):
            label = _words(value)
            if _safe(value, 256) and _matches(label, query) and (not command or query == label):
                labels.setdefault(label, set()).add(ref)
    # Prefer the longest complete name at each position. Keep a shorter name if
    # the owner also mentioned it separately, e.g. "Ink en Ink Pro".
    found = {}
    tokens = query.split()
    index = 0
    unrelated = False
    last = 0
    while index < len(tokens) and labels:
        matches = [label for label in labels if tokens[index:index + len(label.split())] == label.split()]
        if not matches:
            index += 1
            continue
        label = max(matches, key=len)
        # Ignore a name mentioned as an example or as part of a different task.
        # Unknown text before the first target must not steer the turn to a later name.
        if found:
            allowed = {"en", "plus", "ook", "met", "in", "project", "sessie", "gesprek"}
        else:
            allowed = {"ga", "werk", "pak", "hervat", "vervolg", "start", "begin", "resume", "continue",
                       "open", "en", "verder", "door", "nu", "maar", "gerust", "even", "weer", "graag",
                       "zelf", "zelfstandig", "tegelijk", "parallel", "de", "het", "mijn", "onze", "dat",
                       "project", "projecten", "sessie", "sessies", "gesprek", "gesprekken", "chat", "chats",
                       "van", "in", "aan", "met", "op", "voor", "vooral", "alsjeblieft"}
        if any(t not in allowed and not mentions_codex(t) for t in tokens[last:index]):
            unrelated = True
        found[label] = labels[label]
        index += len(label.split())
        last = index
    selected = {next(iter(keys)) for keys in found.values() if len(keys) == 1}
    uncertain = any(len(keys & selected) != 1 for keys in found.values() if len(keys) > 1)
    return set().union(*found.values()) if uncertain else selected, uncertain or unrelated


def candidates(turn, catalog: Catalog) -> tuple[list[dict], dict[str, Binding]]:
    """Only show bounded, non-executable metadata. Never use recency to break a tie."""
    if not direct(turn):
        return [], {}
    query = re.sub(r"^(?:(?:he |hey )?eva )?(?=(?:ga|werk|pak|hervat|start|laat|zoek|toon) )",
                   "", _words(turn.text))
    entries = {_ref(turn, row): row for row in catalog.sessions}
    if len(entries) != len(catalog.sessions):
        return [], {}
    command = turn.text.startswith("/codex ")
    if command:
        query = _words(turn.text[7:].partition(" ")[0])
    selected, ambiguous = _targets(query, entries, command=command)
    wanted = set(query.split()) - {"codex", "project", "projecten", "mijn", "in", "de", "op", "en", "een"}
    def rank(ref):
        row = entries[ref]
        hits = wanted.intersection(_words(_label(row) + " " + row.title).split())
        return (ref not in selected, -len(hits))

    results = [{"title": _safe(entries[k].title, 140), "folder": _safe(PureWindowsPath(entries[k].cwd).name, 80),
                "project": _label(entries[k]), "ref": k} for k in sorted(entries, key=rank)[:20]]
    if (catalog.truncated or ambiguous or not 1 <= len(selected) <= 6 or not execution_text(turn)
            or len({PureWindowsPath(entries[k].cwd) for k in selected}) != len(selected)):
        return results, {}
    return results, {k: Binding(k, row.thread_id, row.cwd, _label(row))
                     for k, row in entries.items() if k in selected}


def task_for(project: Binding, instruction: str) -> str:
    """Persist only the owner's task and proof of this one selection, never a reusable pairing."""
    digest = canonical_sha256(["EvaCodexTurn/v2", project.project_id, project.thread_id, project.cwd,
                               project.name, instruction])
    return f"Codex · {project.name} · {instruction}\n[{digest}]"
