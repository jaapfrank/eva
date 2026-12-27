"""Read the current account's local Codex thread index without loading a thread."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import PureWindowsPath
from uuid import UUID

_PAGE_SIZE = 50
_MAX_PAGES = 6
_SOURCES = ("appServer", "vscode", "cli", "exec", "unknown")


@dataclass(frozen=True, slots=True, repr=False)
class Session:
    thread_id: str
    cwd: str
    title: str
    project_id: str | None
    project_name: str | None = None


@dataclass(frozen=True, slots=True)
class Catalog:
    sessions: tuple[Session, ...] = field(repr=False)
    truncated: bool


def valid_thread_id(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        uid = UUID(value)
    except ValueError:
        return False
    return uid.int != 0 and str(uid) == value


def _plain(value: str, limit: int) -> bool:
    return (0 < len(value) <= limit and value.isprintable()
            and value == value.strip() and unicodedata.is_normalized("NFC", value))


def local_folder(value: object) -> str | None:
    """Canonical local drive path. Never resolve a path against the host filesystem."""
    if not isinstance(value, str) or not _plain(value, 32767) or not re.match(r"^[A-Za-z]:[\\/]", value):
        return None
    path = PureWindowsPath(value)
    if len(path.parts) < 2 or str(path) != value.replace("/", "\\"):
        return None
    for part in path.parts[1:]:
        if (len(part) > 255 or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                or re.search(r'[<>:"|?*]', part)):
            return None
    return path.drive.upper() + str(path)[2:]


def _session(row: dict, identifier: str) -> Session | None:
    if (row.get("ephemeral") is not False or row.get("archived", False) is not False
            or row.get("source") not in _SOURCES
            or any(row.get(key) is not None for key in
                   ("parentThreadId", "attachedToThreadId", "agentNickname", "agentRole", "archivedAt"))):
        return None
    status = row.get("status")
    if not isinstance(status, dict) or status.get("type") not in ("active", "idle", "notLoaded"):
        return None
    folder = local_folder(row.get("cwd"))
    if not folder:
        return None
    environments = row.get("environments")
    if environments is not None and (
            not isinstance(environments, list) or len(environments) != 1
            or not isinstance(environments[0], dict) or environments[0].get("environmentId") != "local"
            or local_folder(environments[0].get("cwd")) != folder):
        return None
    project = row.get("projectId")
    if project is not None and (not isinstance(project, str) or not _plain(project, 256)):
        return None
    title = row.get("name")
    if title is None or title == "":
        title = PureWindowsPath(folder).name
    if not isinstance(title, str) or not _plain(title, 256):
        return None
    return Session(identifier, folder, title, project)


def _index(client, method: str, **filters) -> tuple[list[dict], bool]:
    """Bound both kinds of index scans and reject cursor loops."""
    result: list[dict] = []
    seen_cursors: set[str] = set()
    cursor = None
    for _ in range(_MAX_PAGES):
        page = client.call(method, limit=_PAGE_SIZE, cursor=cursor, **filters)
        if not isinstance(page, dict) or getattr(client, "refused", False) is True:
            return [], True
        rows = page.get("data")
        if not isinstance(rows, list) or len(rows) > _PAGE_SIZE:
            return [], True
        result.extend(row for row in rows if isinstance(row, dict))
        cursor = page.get("nextCursor")
        if cursor is None:
            return result, False
        if not isinstance(cursor, str) or not _plain(cursor, 4096) or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    return result, True


def _project_names(client, sessions: tuple[Session, ...]) -> tuple[Session, ...]:
    wanted = {s.project_id for s in sessions if s.project_id is not None}
    if not wanted:
        return sessions
    try:
        projects, partial = _index(client, "project/list")
    except (OSError, RuntimeError):
        # Older app servers may support the thread index but not project labels.
        return sessions
    if partial:
        return sessions
    assignments: dict[str, tuple[str, set[PureWindowsPath]]] = {}
    seen: set[str] = set()
    for row in projects:
        key = row.get("id")
        if not isinstance(key, str) or key not in wanted:
            continue
        if key in seen:
            assignments.pop(key, None)
            continue
        seen.add(key)
        name, roots = row.get("name"), row.get("roots")
        if not isinstance(name, str) or not _plain(name, 256) or not isinstance(roots, list):
            continue
        paths = {PureWindowsPath(folder) for root in roots if isinstance(root, dict)
                 and (folder := local_folder(root.get("path"))) is not None}
        if paths:
            assignments[key] = (name, paths)
    enriched = []
    for session in sessions:
        entry = assignments.get(session.project_id or "")
        if entry and any(PureWindowsPath(session.cwd).is_relative_to(path) for path in entry[1]):
            session = replace(session, project_name=entry[0])
        enriched.append(session)
    return tuple(enriched)


def discover(client) -> Catalog:
    """Keep distinct chats in a shared folder. Never pick a winner by recency."""
    rows, truncated = _index(client, "thread/list", currentAccountOnly=True, useStateDbOnly=True,
                             archived=False, includeAttachedThreads=False, sourceKinds=list(_SOURCES),
                             sortKey="updated_at", sortDirection="desc")
    found: dict[str, Session | None] = {}
    for row in rows:
        key = row.get("id")
        if not isinstance(key, str) or not valid_thread_id(key):
            continue
        entry = _session(row, key)
        if key in found and found[key] != entry:
            # A concurrent move or rename invalidates both sightings.
            found[key] = None
            truncated = True
        else:
            found[key] = entry
    sessions = tuple(item for item in found.values() if item is not None)
    if not truncated:
        sessions = _project_names(client, sessions)
    if getattr(client, "refused", False) is True:
        return Catalog((), True)
    return Catalog(sessions, truncated)
