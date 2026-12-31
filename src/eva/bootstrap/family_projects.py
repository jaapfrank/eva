"""Private project selection and evidence for the existing family context."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re

from eva.application import task_runtime
from eva.adapters.connectors.project_progress import project_progress, valid_branch as valid_branch
from eva.bootstrap.codex_projects import mentions_codex as mentions_codex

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
    return _snapshots(_selections(prefs), now, ids, read)


def _snapshots(catalog, now, ids, read):
    selected = [p for key, p in catalog.items() if ids is None or key in ids]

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


def attach_projects(facts, prefs, now, read, ids=None, *, catalog=None):
    if ids is not None and not ids:
        return
    primary = _default_id(prefs)
    if catalog is None:
        catalog = _selections(prefs)
    for row in _snapshots(catalog, now, ids, read):
        if row["project_id"] == primary:
            facts["project"] = row
        else:
            facts.setdefault("projects", []).append(row)


def requested_projects(prefs, text, recent, *, explicit_only=False):
    """Return selected IDs, or None only for a continuation without a named source.

    An empty set forbids opening any source, including the last delivered one.
    """
    return task_runtime.engine().initiative_project_choices(prefs, text, recent, explicit_only)


_GREETING = re.compile(r"^\s*(?:hey|hé|hee|hoi|hallo|dag|hi|goede\w+)(?:\s*[,!:]\s*|\s+)")
_ADDRESS = re.compile(r"\s*[,!:]|\s+(?:hoe|wat|welke?|waar|kun|kan|wil|geef|laat|toon|vertel|ga|heb)\b")


def _matches(message, candidates):
    return task_runtime.engine().household_project_matches(message, candidates)


def opening_id(option, prefs):
    if option.get("project") is True:
        return option.get("project_id", _default_id(prefs))
    return None


def openings_for(prefs, catalog=None):
    """Bind new openings to one id, checkout and ref. Retain legacy scopes."""
    return task_runtime.engine().household_openings(prefs, _selections(prefs) if catalog is None else catalog)


def project_view(facts, option, prefs, catalog=None):
    """Neither another project nor the general portfolio belongs in a proposal."""
    key = opening_id(option, prefs)
    if catalog is None:
        catalog = _selections(prefs) if key is not None else {}
    return task_runtime.engine().household_project_view(facts, key, catalog)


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
