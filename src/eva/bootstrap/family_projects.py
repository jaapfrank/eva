"""Private project selection and evidence for the existing family context."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import re

from eva.adapters.connectors.project_progress import project_progress, valid_branch
from eva.bootstrap.codex_projects import mentions_codex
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
    extra = prefs.get("projects")
    rows = extra if isinstance(extra, list) and len(extra) <= 6 else []
    main = prefs.get("project")
    if isinstance(main, dict):
        rows = [dict(main, project_id=_default_id(prefs)), *rows]
    rows = [p for p in rows if isinstance(p, dict) and isinstance(p.get("project_id"), str)
            and _ID.fullmatch(p["project_id"])]
    counts = Counter(p["project_id"] for p in rows)
    result = {}
    for p in rows:
        key = p["project_id"]
        name = p.get("name")
        if (counts[key] != 1 or not isinstance(name, str) or not name.strip()
                or not name.isprintable() or len(name) > 60):
            continue
        legacy = key == _default_id(prefs) and "project_id" not in main
        kind = p.get("kind", "git")
        if kind not in ("git", "outputs") or (key == _default_id(prefs) and kind != "git"):
            continue
        if not legacy and (not isinstance(p.get("path"), str) or not p["path"].startswith("/")):
            continue
        if kind == "git" and (not legacy or "branch" in p) and not valid_branch(p.get("branch")):
            continue
        result[key] = {**p, "name": name.strip(), "kind": kind}
    return result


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
    # A configured checkout is no evidence about the user's current Codex sessions.
    if mentions_codex(text):
        return set()
    selected = _selections(prefs)
    if not selected:
        return set()
    names = {key: (p["name"], key) for key, p in selected.items()}
    terms = {key: [] for key in selected}
    for o in prefs.get("openings", []):
        key = o.get("project_id", _default_id(prefs))
        if (o.get("project") is True and isinstance(key, str) and key in terms
                and isinstance(o.get("terms"), list)):
            terms[key].extend(t for t in o["terms"][:24] if isinstance(t, str) and len(t) >= 3)

    def normalized(value):
        return " ".join(value.casefold().split())

    def matches(message, candidates):
        message = normalized(message)
        # A project may share the assistant's name. A greeting or vocative is
        # not a reason to run Git or include private subjects in the next turn.
        # Match occurrences, not whole labels. "Brug Noord en Brug" names
        # two projects, while "Brug Noord" alone names just the longer one.
        spans = {}
        for key, labels in candidates.items():
            for label in labels:
                label = normalized(label)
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

    direct, text = matches(text, names)
    if direct is None:
        return set()
    if direct:
        return direct
    if explicit_only:
        return set()
    if _PROJECT.search(text):
        return set(selected)
    related, _ = matches(text, terms)
    if related is None:
        return set()
    if related:
        return related
    if _CONTINUE.search(text):
        for msg in reversed(recent[-10:]):
            if msg.role in ("Gebruiker", "user", "Eerder privégesprek"):
                content = msg.text
                if msg.role == "Eerder privégesprek":
                    # The continuity projection may also include the model's reply.
                    # Only the person's own portion may select a project.
                    content = content.partition("geen nieuwe opdracht: ")[2].partition("\nEerdere reactie van ")[0]
                if mentions_codex(content):
                    return set()
                prior, _ = matches(content, names)
                if prior is None:
                    return set()
                if prior:
                    return prior if len(prior) == 1 else set()
        if len(selected) == 1:
            return set(selected)
        return None
    return set()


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
