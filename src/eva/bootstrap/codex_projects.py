"""Resolve explicit private owner commands against one complete local Codex binding."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
import re
import unicodedata
from uuid import UUID

from eva.application.conversation import ConversationTurn
from eva.application.voice_context import current_voice_context
from eva.bootstrap.family_projects import _selections
from eva.contracts.canonical_json import canonical_sha256


@dataclass(frozen=True)
class Binding:
    project_id: str
    thread_id: str = field(repr=False)
    cwd: str = field(repr=False)
    name: str
    source_path: str = field(repr=False)


def _uuid(value) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        uid = UUID(value)
    except ValueError:
        return False
    return uid.int != 0 and str(uid) == value


def _clean(value) -> bool:
    return (isinstance(value, str) and value.isprintable() and value == value.strip()
            and unicodedata.is_normalized("NFC", value))


def _local_folder(cwd) -> bool:
    # Drive-relative paths, device namespaces, UNC shares and NTFS aliases
    # cannot identify an unambiguous local checkout from WSL.
    if not _clean(cwd) or not re.match(r"^[A-Za-z]:[\\/]", cwd):
        return False
    path = PureWindowsPath(cwd)
    return (len(path.parts) > 1 and str(path) == cwd.replace("/", "\\")
            and all(not part.endswith((" ", ".")) and not PureWindowsPath(part).is_reserved()
                    and not re.search(r'[<>:"|?*]', part) for part in path.parts[1:]))


def linked_projects(prefs) -> dict[str, Binding]:
    """Never silently drop a project or guess a replacement thread for a stale selection."""
    if not isinstance(prefs, dict) or not _uuid(prefs.get("principal")) or not _uuid(prefs.get("binding")):
        return {}
    sessions = prefs.get("codex_sessions")
    extra = prefs.get("projects", [])
    if not isinstance(sessions, dict) or not isinstance(extra, list) or not isinstance(prefs.get("project"), dict):
        return {}
    projects = _selections(prefs)
    if len(projects) != 1 + len(extra) or projects.keys() != sessions.keys() or "alle" in projects:
        return {}
    result: dict[str, Binding] = {}
    for key, project in projects.items():
        link = sessions[key]
        source = project.get("path")
        if (not isinstance(link, dict) or set(link) != {"thread_id", "cwd", "source_path"}
                or not _uuid(link["thread_id"]) or not _local_folder(link["cwd"])
                or not _clean(project["name"]) or not _clean(source) or link["source_path"] != source
                or not source.startswith("/") or source.startswith("//") or source == "/"
                or str(PurePosixPath(source)) != source or ".." in PurePosixPath(source).parts):
            return {}
        result[key] = Binding(key, link["thread_id"], link["cwd"], project["name"], source)
    rows = result.values()
    if any(len(unique) != len(result) for unique in (
            {r.thread_id for r in rows}, {PureWindowsPath(r.cwd) for r in rows},
            {r.name.casefold() for r in rows}, {r.source_path for r in rows})):
        return {}
    return result


def task_for(binding: Binding, instruction: str) -> str:
    """Bind the full instruction to this exact private mapping without publishing it."""
    digest = canonical_sha256({"contract": "EvaCodexProject/v1", "binding": asdict(binding),
                               "instruction": instruction})
    return f"Codex · {binding.project_id} · {instruction}\n[{digest}]"


_COMMAND = re.compile(r"/codex ([a-z0-9][a-z0-9_-]{0,47}) (.+)")
_NOT_WORK = re.compile(
    r"/codex|\?|(?:^|\W)(?:niet|geen|nooit|niets|niks|stop|stoppen|annuleer|pauzeer|wacht|"
    r"no|not|never|don['’]?t|cancel|pause|demo|voorbeeld|example|dry[ -]?run|simuleer|simulatie|"
    r"status|voortgang|help|uitleg|misschien|eventueel|straks|later|morgen)(?:\W|$)"
)
_PLACEHOLDER = re.compile(r"(?:(?:jouw?|je|vul|your) )?(?:opdracht|instructie|instruction|task|test|todo|placeholder|taak)[.! ]*")


def selection(turn: ConversationTurn, prefs) -> tuple[tuple[Binding, str], ...]:
    """The caller must validate live membership and the exact Telegram bridge on every use."""
    if (turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
            or current_voice_context() is not None or any(field is not None for field in (
                turn.project_id, turn.observation_binding, turn.media_context, turn.media_context_sha256,
                turn.reply_context, turn.reply_context_sha256))):
        return ()
    match = _COMMAND.fullmatch(turn.text)
    if not match or not _clean(turn.text) or len(turn.text.encode()) > 8192:
        return ()
    target, instruction = match.groups()
    body = "".join(c for c in unicodedata.normalize("NFKD", instruction).casefold()
                   if not unicodedata.combining(c))
    if (not body or not body[0].isalpha() or _NOT_WORK.search(body) or _PLACEHOLDER.fullmatch(body)
            or re.match(r"(?:hoe|wat|waar|wie|wanneer|waarom|kan|kun|mag|zou|stel dat)\b", body)):
        return ()
    projects = linked_projects(prefs)
    if not projects:
        return ()
    channel, principal = turn.conversation_id, turn.principal_id
    if not ((channel == "dashboard:" + prefs["binding"] and principal == prefs["principal"])
            or (re.fullmatch(r"telegram:[1-9][0-9]{0,18}", channel)
                and principal in (channel, prefs["principal"]))):
        return ()
    if target == "alle" and 2 <= len(projects) <= 6:
        return tuple((project, instruction) for project in projects.values())
    if target in projects:
        return ((projects[target], instruction),)
    return ()
