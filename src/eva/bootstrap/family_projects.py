"""Private project selection and evidence for the existing family context."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re

from eva.application import task_runtime
from eva.adapters.connectors.project_progress import project_progress, valid_branch as valid_branch
from eva.bootstrap.codex_projects import mentions_codex as mentions_codex
from eva.contracts.canonical_json import canonical_sha256

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_PROJECT = re.compile(r"\b(?:project(?:en|je|jes|status)?|repo(?:s|sitory)?|commits?|codebasis|git)\b")
_CONTINUE = re.compile(
    r"\b(?:ga door|doorwerken|verder|hervat|pak .{1,80} op|daarmee|hiermee|ermee|hoe ver|hoever|voortgang|"
    r"waar waren we|waar zijn we|hoe staat het|doe maar)\b|^\s*(?:ja|akkoord|prima)[ .!]*$"
)


def _default_id(prefs):
    main = prefs.get("project")
    key = main.get("project_id", "default") if isinstance(main, dict) else None
    return key if isinstance(key, str) and _ID.fullmatch(key) else None


def _selections(prefs):
    """No discovery. An ambiguous id never chooses the first configured directory."""
    return task_runtime.engine().initiative_projects(prefs)


def project_snapshots(prefs, now, *, ids=None, read=project_progress):
    """Only call after authenticating the person and matching their profile binding."""
    selected = [p for key, p in _selections(prefs).items() if ids is None or key in ids]

    def snapshot(p):
        base = {key: p[key] for key in ("project_id", "name", "kind")}
        base.update(status="unknown", is_execution_permission=False)
        if p["kind"] == "outputs":
            from eva.adapters.connectors.project_outputs import project_outputs
            return project_outputs(p, now) or base
        current = read(p, now)
        return dict(base, branch=p.get("branch"), status=current.get("status", "recent") if current else "unknown",
                    recent_local_commits=current["recent_local_commits"] if current else [])

    if len(selected) < 2:
        return [snapshot(p) for p in selected]
    # The checkout deadline must not accumulate across unrelated projects.
    with ThreadPoolExecutor(max_workers=len(selected), thread_name_prefix="project-read") as pool:
        return list(pool.map(snapshot, selected))


def attach_projects(facts, prefs, now, read, ids=None):
    if ids is not None and not ids:
        return
    for row in project_snapshots(prefs, now, ids=ids, read=read):
        if row["project_id"] == _default_id(prefs):
            facts["project"] = row
        else:
            facts.setdefault("projects", []).append(row)


def requested_projects(prefs, text, recent, *, explicit_only=False):
    """Return selected IDs, or None only for a continuation without a named source.

    An empty set forbids opening any source, including the last delivered one.
    """
    return task_runtime.engine().initiative_project_choices(prefs, text, recent, explicit_only)


def _normalized(value):
    return " ".join(value.casefold().split())


def _matches(message, candidates):
    message = _normalized(message)
    # A project may share the assistant's name. A greeting or vocative is
    # not a reason to run Git or include private subjects in the next turn.
    # Match occurrences, not whole labels. "Brug Noord en Brug" names
    # two projects, while "Brug Noord" alone names just the longer one.
    spans = {}
    for key, labels in candidates.items():
        for label in labels:
            label = _normalized(label)
            if not label or label not in message:
                continue
            token = r"(?<!\w)" + re.escape(label) + r"(?!\w)"
            for hit in re.finditer(token, message):
                spans.setdefault(hit.span(), set()).add(key)
    found = set()
    covered = cut = 0
    greeting = re.match(r"^\s*(?:hey|hé|hee|hoi|hallo|dag|hi|goede\w+)(?:\s*[,!:]\s*|\s+)", message)
    address = re.compile(r"\s*[,!:]|\s+(?:hoe|wat|welke?|waar|kun|kan|wil|geef|laat|toon|vertel|ga|heb)\b")
    for left, right in sorted(spans, key=lambda span: (span[0], -span[1])):
        if right <= covered:
            continue
        covered = right
        if len(spans[left, right]) != 1:
            # A shared name cannot select a directory, even via fallback.
            return None, message
        suffix = message[right:].lstrip()
        heading = suffix.startswith(":") and (_PROJECT.search(suffix) or _CONTINUE.search(suffix))
        if (greeting and left == greeting.end()) or (left == 0 and not heading and address.match(message, right)):
            cut = right
            continue
        found.update(spans[left, right])
    # Do not let a term inside a salutation select a different project.
    return found, message[cut:]


def opening_id(option, prefs):
    if option.get("project") is True:
        return option.get("project_id", _default_id(prefs))
    return None


def openings_for(prefs):
    """Bind new openings to one id, checkout and ref. Retain legacy scopes."""
    selected = _selections(prefs)
    result = []
    for option in prefs.get("openings", []):
        if "project_id" not in option:
            result.append(option)
            continue
        key = opening_id(option, prefs)
        item = selected.get(key) if isinstance(key, str) else None
        if item and item["kind"] == "git" and item.get("path") and item.get("branch"):
            result.append({**option, "_selection": canonical_sha256([key, item["path"], item["branch"]])})
    return result


def project_view(facts, option, prefs):
    """Neither another project nor the general portfolio belongs in a proposal."""
    view = {k: v for k, v in facts.items() if k not in ("project", "projects")}
    key = opening_id(option, prefs)
    if key is None:
        return view, None
    selection = _selections(prefs).get(key)
    rows = [facts.get("project"), *facts.get("projects", [])]
    current = next((p for p in rows if p and p["project_id"] == key), None)
    if (selection and current and current["kind"] == "git" and current["status"] == "recent"
            and current["recent_local_commits"]):
        view["project"] = current
    return view, selection


def topic_for(option):
    return [option["topic"], option["project_id"]] if "project_id" in option else option["topic"]


def resume_project(facts, prefs, option, text, now, read):
    """For a short reply without a project name, verify only the delivered source."""
    if option.get("project") is not True:
        return facts
    if "project" in facts or "projects" in facts or not _CONTINUE.search(text.casefold()):
        return facts
    view = dict(facts)
    attach_projects(view, prefs, now, read, {opening_id(option, prefs)})
    return view
