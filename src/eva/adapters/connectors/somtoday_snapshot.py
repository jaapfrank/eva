"""Validate, publish and compare private Somtoday snapshots for a single verified login."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import NamedTuple


FIELDS = {
    "lessons": ({"when", "subject"}, {"room"}),
    "work": ({"when", "subject", "kind", "detail"}, set()),
    "grades": ({"subject", "result"}, {"weight", "average", "when"}),
}


# Keep the publisher usable by the isolated browser without the Eva package.
_UNSAFE_TEXT = re.compile(r"(?i)https?[:/]|@|www\.|\d{9,}|[a-z0-9_-]{40}")


def valid_snapshot(doc):
    sections = doc.get("sections")
    if not isinstance(sections, list) or not sections or any(not isinstance(s, str) or s not in FIELDS for s in sections):
        return False
    for name, (required, optional) in FIELDS.items():
        rows = doc.get(name, [])
        if (name in sections and name not in doc) or not isinstance(rows, list) or len(rows) > (160 if name == "grades" else 80) or (rows and name not in sections):
            return False
        allowed = required | optional
        for row in rows:
            if name == "grades" and isinstance(row, dict) and row.keys() == {"subject", "average"}:
                pass
            elif not isinstance(row, dict) or not required <= row.keys() <= allowed:
                return False
            for key, text in row.items():
                if (not isinstance(text, str) or not text.strip() or not text.isprintable()
                        or len(text) > (1200 if key == "detail" else 60)
                        or _UNSAFE_TEXT.search(text)):
                    return False
    return True


def login_generation(directory):
    marker = directory / "login-started"
    if marker.is_symlink():
        raise ValueError("invalid login marker")
    if marker.exists():
        stat = marker.stat()
        return f"{stat.st_ino}-{stat.st_mtime_ns}"
    return None


def selection_digest(cfg):
    name = cfg.get("portal_name") or cfg["student"]
    return hashlib.sha256(name.strip().casefold().encode()).hexdigest()


_HISTORY = ".school-grades-v1.json"
_MAX_KEYS = 4096
_MONTHS = "januari februari maart april mei juni juli augustus september oktober november december".split()


def grade_digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _private_json(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError("untrusted school state")
        doc = json.loads(stream.read(limit + 1))
        if not isinstance(doc, dict):
            raise ValueError("invalid school state")
        return doc


def _replace_json(path, data):
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _grade_day(raw, today):
    """Match Dutch display variants. A test date need not be its publication date."""
    text = " ".join(raw.casefold().split())
    if text in ("vandaag", "gisteren"):
        return (today - timedelta(days=int(text == "gisteren"))).isoformat()
    match = re.fullmatch(r"(\d{1,2})[-/ ]([a-z]+\.?|\d{1,2})(?:[-/ ](\d{4}))?", text)
    if not match:
        return text
    day, label, year = match.groups()
    if label.rstrip(".") == "sept":
        label = "sep"
    month = int(label) if label.isdigit() else next(
        (i for i, name in enumerate(_MONTHS, 1) if label.rstrip(".") in (name, name[:3])), 0)
    try:
        school_year = today.year + int(today.month >= 8) - int(month >= 8)
        date = today.replace(year=int(year) if year else school_year, month=month, day=int(day))
        return date.isoformat()
    except ValueError:
        return text


class _GradeIdentity(NamedTuple):
    index: int
    course: str
    group: str
    key: str
    score_hash: str


def _individuals(rows, scope, checked):
    today = checked.astimezone(ZoneInfo("Europe/Amsterdam")).date()
    courses, dates = {}, {}
    for index, row in enumerate(rows):
        if row.get("result", "-").strip() in {"-", "–", "—"}:
            continue
        subject = " ".join(row["subject"].casefold().split())
        raw = row.get("when", "")
        if raw not in dates:
            dates[raw] = _grade_day(raw, today)
        if subject not in courses:
            courses[subject] = grade_digest(scope, subject)
        day, course = dates[raw], courses[subject]
        group = grade_digest(course, day) if day else course
        title = getattr(row, "title_digest", "")
        identity = grade_digest(group, title) if title else group
        score = grade_digest(scope, identity, row["result"].strip().casefold().replace(",", "."))
        yield _GradeIdentity(index, course, group, identity, score)


def _observed(rows, seen):
    """Build the baseline and disambiguate new siblings in one pass over the rows."""
    counts, identities = Counter(), Counter()
    keys, dated, siblings, expanded = set(), {}, set(), set()
    for item in rows:
        counts[item.group] += 1
        identities[item.key] += 1
        keys.update((item.course, item.group, item.key))
        if item.group != item.course and item.course not in dated:
            dated[item.course] = grade_digest(item.course, "dated")
        if item.key != item.group and item.key in seen:
            siblings.add(item.group)
    keys.update(dated.values())
    # A renamed test is not a new test. Require a known sibling and a larger group.
    for group, count in counts.items():
        for size in range(2, count + 1):
            marker = grade_digest(group, size)
            keys.add(marker)
            if size == count and group in siblings and marker not in seen:
                expanded.add(group)
    return keys, identities, dated, expanded


def _grade_scope(directory, cfg):
    login = login_generation(directory)
    if cfg.get("login", login) != login:
        raise ValueError("school login changed during refresh")
    return [cfg["principal"], cfg["binding"], cfg["student"], selection_digest(cfg), login]


def _bound_snapshot(doc, scope):
    return (doc.get("source") == "Somtoday" and doc.get("status") == "ok"
            and [doc.get(k) for k in ("principal", "binding", "student", "selection", "login")] == scope
            and valid_snapshot(doc))


def fresh_grade_indices(directory, cfg, doc, now) -> list[int]:
    """Recheck the original observation time and exact row on a bound school snapshot."""
    try:
        directory = Path(directory)
        if directory.is_symlink() or directory.stat().st_mode & 0o077:
            return []
        scope = _grade_scope(directory, cfg)
        if not _bound_snapshot(doc, scope):
            return []
        indices = doc.get("new_grade_indices")
        if (not isinstance(indices, list) or not indices or len(indices) > len(doc["grades"])
                or not all(type(i) is int and 0 <= i < len(doc["grades"]) for i in indices)
                or _private_json(directory / "school.json", 131072) != doc):
            return []
        state = _private_json(directory / _HISTORY, 393216)
        if state.get("owner") != grade_digest(scope) or state["checked_at"] != doc["checked_at"]:
            return []
        checked = datetime.fromisoformat(doc["checked_at"])
        if checked > now:
            return []
        current = {token for _, first, token in state["recent"].values()
                   if now - timedelta(days=1) < datetime.fromisoformat(first) <= checked}
        return [i for i in sorted(set(indices))
                if grade_digest(scope, doc["checked_at"], i, doc["grades"][i]) in current]
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return []


def _grade_changes(directory, cfg, data, now):
    # Bind even the private history to a single login and verified selection. Never
    # compare two accounts or reuse a previous member's first-observation times.
    scope = _grade_scope(directory, cfg)
    if "grades" in data and data["login"] != scope[-1]:
        return []
    owner = grade_digest(scope)
    path = directory / _HISTORY
    state = _private_json(path, 393216)
    seen, recent = set(), {}
    if state.get("owner") == owner:
        if datetime.fromisoformat(state["checked_at"]) > now:
            return []
        seen = set(state["seen"])
        recent = state["recent"]
        if (len(seen) > _MAX_KEYS or any(not re.fullmatch("[0-9a-f]{64}", key) for key in seen)
                or not isinstance(recent, dict)):
            raise ValueError("invalid school history")
    elif not state:
        # Seed the old-format snapshot even if this first scheduled poll failed.
        old = _private_json(directory / "school.json", 131072)
        if _bound_snapshot(old, scope):
            checked = datetime.fromisoformat(old["checked_at"])
            if checked <= now:
                seen, *_ = _observed(_individuals(old.get("grades", []), scope, checked), seen)
    rows = list(_individuals(data.get("grades", []), scope, now))
    if not rows and state:
        return []  # Partial reads, outages and averages cannot erase the last real baseline.
    observed, identities, dated, expanded = _observed(rows, seen)
    active, indices = {}, []
    for index, course, group, key, score in rows:
        if identities[key] != 1:
            continue
        if key in recent:
            prior, first, _ = recent[key]
            if prior != score or not timedelta() <= now - datetime.fromisoformat(first) < timedelta(days=1):
                continue
        elif seen and key not in seen and (group not in seen or group in expanded):
            # A previously undated grade becoming dated is not evidence of a new test.
            if course in seen and group != course and dated[course] not in seen:
                continue
            first = now.isoformat()
        else:
            continue
        active[key] = [score, first, grade_digest(scope, data["checked_at"], index, data["grades"][index])]
        indices.append(index)
    seen.update(observed)
    if not seen or len(seen) > _MAX_KEYS:
        return []
    _replace_json(path, {"owner": owner, "checked_at": now.isoformat(),
                         "seen": sorted(seen), "recent": active})
    return indices


def publish(directory, cfg, result, now):
    """Replace even on failure. Never carry a grade or deadline into an unchecked snapshot."""
    now = now.astimezone(UTC)
    data = {"source": "Somtoday", "checked_at": now.isoformat(),
            **{k: cfg[k] for k in ("principal", "binding", "student")}}
    if valid_snapshot(result):
        data.update(status="ok", sections=result["sections"], login=cfg.get("login"), selection=selection_digest(cfg))
        data.update({name: result[name] for name in result["sections"]})
    else:
        data["status"] = "unavailable"
    try:
        indices = _grade_changes(directory, cfg, data, now)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        indices = []  # A history fault must never prevent removal of a stale private snapshot.
    if "grades" in data:
        data["new_grade_indices"] = indices
    _replace_json(directory / "school.json", data)
