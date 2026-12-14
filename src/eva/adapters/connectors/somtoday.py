"""Somtoday parent portal. Only verified student-specific, visible read-only fields."""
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
from urllib.parse import urlsplit


FIELDS = {
    "lessons": ({"when", "subject"}, {"room"}),
    "work": ({"when", "subject", "kind", "detail"}, set()),
    "grades": ({"subject", "result"}, {"weight", "average", "when"}),
}


def valid_snapshot(doc):
    sections = doc.get("sections")
    if not isinstance(sections, list) or not sections or not set(sections) <= FIELDS.keys():
        return False
    for name, (required, optional) in FIELDS.items():
        rows = doc.get(name, [])
        if (name in sections and name not in doc) or not isinstance(rows, list) or len(rows) > (160 if name == "grades" else 80) or (rows and name not in sections):
            return False
        for row in rows:
            if name == "grades" and isinstance(row, dict) and row.keys() == {"subject", "average"}:
                pass
            elif not isinstance(row, dict) or not required <= row.keys() <= required | optional:
                return False
            for key, text in row.items():
                if (not isinstance(text, str) or not text.strip() or not text.isprintable()
                        or len(text) > (1200 if key == "detail" else 60)
                        or re.search(r"(?i)https?[:/]|@|www\.|\d{9,}|[a-z0-9_-]{40}", text)):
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


def _digest(*parts):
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


class _ResultRow(dict):
    # This attribute is transient. Neither a test title nor its hash enters school.json.
    title_digest = ""


def _grade_day(raw, checked):
    """Match Dutch display variants. A test date need not be its publication date."""
    text = " ".join(raw.casefold().split())
    today = checked.astimezone(ZoneInfo("Europe/Amsterdam")).date()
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
    for index, row in enumerate(rows):
        if row.get("result", "-").strip() in {"-", "–", "—"}:
            continue
        subject = " ".join(row["subject"].casefold().split())
        day = _grade_day(row.get("when", ""), checked)
        course = _digest(scope, subject)
        group = _digest(course, day) if day else course
        title = getattr(row, "title_digest", "")
        identity = _digest(group, title) if title else group
        score = _digest(scope, identity, row["result"].strip().casefold().replace(",", "."))
        yield _GradeIdentity(index, course, group, identity, score)


def _observed(rows):
    counts = Counter(item.group for item in rows)
    for item in rows:
        yield from (item.course, item.group, item.key)
        if item.group != item.course:
            yield _digest(item.course, "dated")
    for group, count in counts.items():
        for size in range(2, count + 1):
            yield _digest(group, size)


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
        if state.get("owner") != _digest(scope) or state["checked_at"] != doc["checked_at"]:
            return []
        checked = datetime.fromisoformat(doc["checked_at"])
        if checked > now:
            return []
        current = {token for _, first, token in state["recent"].values()
                   if now - timedelta(days=1) < datetime.fromisoformat(first) <= checked}
        return [i for i in sorted(set(indices))
                if _digest(scope, doc["checked_at"], i, doc["grades"][i]) in current]
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return []


def _grade_changes(directory, cfg, data, now):
    # Bind even the private history to a single login and verified selection. Never
    # compare two accounts or reuse a previous member's first-observation times.
    scope = _grade_scope(directory, cfg)
    if "grades" in data and data["login"] != scope[-1]:
        return []
    owner = _digest(scope)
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
                seen.update(_observed(list(_individuals(old.get("grades", []), scope, checked))))
    rows = list(_individuals(data.get("grades", []), scope, now))
    identities = Counter(item.key for item in rows)
    counts = Counter(item.group for item in rows)
    # A changed title alone may be a correction. Only recognize an additional
    # test when a known sibling is visible and the group exceeds its past size.
    expanded = {item.group for item in rows if item.key != item.group and item.key in seen
                and counts[item.group] > 1 and _digest(item.group, counts[item.group]) not in seen}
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
            if course in seen and group != course and _digest(course, "dated") not in seen:
                continue
            first = now.isoformat()
        else:
            continue
        active[key] = [score, first, _digest(scope, data["checked_at"], index, data["grades"][index])]
        indices.append(index)
    seen.update(_observed(rows))
    if not seen or len(seen) > _MAX_KEYS:
        return []
    if not rows and state:
        return []  # Partial reads, outages and averages cannot erase the last real baseline.
    _replace_json(path, {"owner": owner, "checked_at": now.isoformat(),
                         "seen": sorted(seen), "recent": active})
    return indices


def publish(directory, cfg, result, now):
    """Replace even on failure. Never carry a grade or deadline into an unchecked snapshot."""
    data = {"source": "Somtoday", "checked_at": now.astimezone(UTC).isoformat(),
            **{k: cfg[k] for k in ("principal", "binding", "student")}}
    if valid_snapshot(result):
        data.update(status="ok", sections=result["sections"], login=cfg.get("login"), selection=selection_digest(cfg))
        data.update({name: result[name] for name in result["sections"]})
    else:
        data["status"] = "unavailable"
    try:
        indices = _grade_changes(directory, cfg, data, now.astimezone(UTC))
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        indices = []  # A history fault must never prevent removal of a stale private snapshot.
    if "grades" in data:
        data["new_grade_indices"] = indices
    _replace_json(directory / "school.json", data)


def portal(url):
    address = urlsplit(url)
    return (address.scheme == "https" and address.username is None and address.password is None
            and address.port in (None, 443) and address.hostname in {
                "somtoday.nl", "leerling.somtoday.nl", "elo.somtoday.nl", "ouder.somtoday.nl"})


def read_portal(context, cfg):
    page = context.new_page()
    page.set_default_timeout(8_000)
    page.goto("https://leerling.somtoday.nl/", wait_until="domcontentloaded", timeout=18000)
    try:
        page.get_by_text(re.compile("^(Rooster|Schoolwerk|Huiswerk|Cijfers|Resultaten)$", re.I)).first.wait_for()
    except Exception:
        return {}
    if not portal(page.url):
        return {}
    return read_student(page, cfg)


LABELS = {
    "lessons": ("Rooster", "Agenda"),
    "work": ("Schoolwerk", "Huiswerk"),
    "grades": ("Cijfers", "Resultaten"),
}
COLUMNS = {
    "vak": "subject", "vaknaam": "subject", "les": "subject",
    "datum": "when", "dag": "when", "deadline": "when", "voor": "when",
    "tijd": "time", "aanvang": "time", "lokaal": "room", "locatie": "room",
    "soort": "kind", "type": "kind", "soort werk": "kind",
    "werk": "detail", "huiswerk": "detail", "omschrijving": "detail", "opdracht": "detail",
    "cijfer": "result", "resultaat": "result", "weging": "weight", "gewicht": "weight",
    "gemiddelde": "average", "gem.": "average",
}


def table_records(section, headers, rows):
    fields = [COLUMNS.get(h.strip().casefold()) for h in headers]
    required, optional = FIELDS[section]
    allowed = required | optional | ({"time"} if section != "grades" else set())
    columns = [f for f in fields if f in allowed]
    if (len(set(columns)) != len(columns) or not required <= set(columns)
            or not rows or len(rows) > 80):
        return None
    records = []
    for row in rows:
        if len(row) != len(headers):
            return None
        values = {k: " ".join(v.split()) for k, v in zip(fields, row) if k in allowed and v.strip()}
        if not required <= values.keys():
            return None
        if "time" in values:
            values["when"] += " " + values.pop("time")
        records.append(values)
    return records if valid_snapshot({"sections": [section], section: records}) else None


def student_visible(page, student):
    if not portal(page.url):
        return False
    selected = page.locator(
        'sl-header.verzorger .menu-avatar .avatar.shown .naam > span:visible, '
        '[aria-label="Geselecteerde leerling"]:visible, '
        'header [aria-label="Leerling"]:visible, [role="combobox"][aria-label="Leerling"]:visible'
    ).all_inner_texts()
    return len(selected) == 1 and " ".join(selected[0].split()).casefold() == student.casefold()


def read_section(page, section, student):
    for label in LABELS[section]:
        link = page.get_by_role("link", name=label, exact=True)
        if link.count() != 1 or not link.is_visible():
            continue
        from urllib.parse import urljoin
        dest = urljoin(page.url, link.get_attribute("href") or "")
        if not portal(dest) or not student_visible(page, student):
            return None
        link.click(timeout=3500)
        page.get_by_role("heading", name=label, exact=True).first.wait_for(timeout=4500)
        if not student_visible(page, student):
            return None
        tables = page.locator('main table:visible, main [role="table"]:visible')
        tables.first.wait_for(timeout=3500)
        for table in tables.all()[:6]:
            headers = table.get_by_role("columnheader").all_inner_texts()
            if not headers:
                continue
            rows = []
            for row in table.get_by_role("row").all()[:81]:
                cells = row.get_by_role("cell").all_inner_texts()
                if cells:
                    rows.append(cells)
            result = table_records(section, headers, rows)
            if result and student_visible(page, student):
                return result
    return None


def _open_parent_tab(page, student, label):
    nav = page.locator("sl-header.verzorger sl-tab-bar.show sl-tab-item:visible")
    tab = nav.get_by_text(label, exact=True)
    if not student_visible(page, student) or tab.count() != 1:
        return False
    tab.click(timeout=3500)
    page.wait_for_url(re.compile(r"https://leerling\.somtoday\.nl/" + label.lower() + r"(?:[/?#].*)?$"),
                      timeout=6000)
    return student_visible(page, student)


def _open_tasks(page, student, day):
    card = day.locator("sl-rooster-huiswerk-stack .card.dagitems:visible")
    if card.count() != 1 or not student_visible(page, student):
        return False
    card.click(timeout=2000)
    return True


def _open_description(page, student, item):
    title = item.locator(".info .titel:visible")
    if title.count() != 1 or not student_visible(page, student):
        return False
    title.click(timeout=2000)
    return True


def _open_result_tab(page, student, label):
    tab = page.locator("sl-cijfers hmy-tab:visible, sl-cijfers hmy-switch:visible").get_by_text(
        label, exact=True)
    if tab.count() != 1 or not student_visible(page, student):
        return False
    tab.click(timeout=2000)
    return True


def _clean(text, limit=60):
    # Keep visible school text only. Never copy contact, media or document links.
    text = " ".join(text.replace("\u200b", "").replace("\xad", "").split())
    text = re.sub(r"(?i)\S*(?:https?[:/]|@|www\.|\d{9,}|[a-z0-9_-]{40})\S*", "…", text)
    text = "".join(c for c in text if c.isprintable())
    return text if len(text) <= limit else text[:limit-1].rstrip() + "…"


def _week_columns(page, monday):
    header = page.locator("sl-rooster-week-header")
    week = header.locator(".weeknummer")
    week.get_by_text(re.compile(rf"^Week\s+0?{monday.isocalendar().week}$", re.I)).wait_for(timeout=3500)
    days = header.locator(".dagen .dag")
    numbers = days.locator("span.nummer").all_inner_texts()
    if len(numbers) not in (5, 7) or numbers != [str((monday + timedelta(days=i)).day) for i in range(len(numbers))]:
        return None
    # The portal keeps adjacent weeks mounted offscreen. Match every column
    # to its rendered header rather than relying on the DOM order.
    return page.locator("sl-rooster-week").evaluate_all("""weeks => {
      const heads = [...document.querySelectorAll('sl-rooster-week-header .dagen .dag')];
      const match = weeks.filter(w => {
        const days = [...w.querySelectorAll('sl-rooster-dag')];
        return days.length === heads.length && days.every((d,i) => {
          const a = d.getBoundingClientRect(), b = heads[i].getBoundingClientRect();
          return a.width > 0 && b.width > 0 && Math.abs(a.x-b.x) < 4;
        });
      });
      if (match.length !== 1) return null;
      return [...match[0].querySelectorAll('sl-rooster-dag')].map(d =>
        [...d.querySelectorAll('sl-rooster-item')].filter(e => e.getBoundingClientRect().width > 0)
          .map(e => [e.querySelector('.bovenregel .titel')?.innerText,
            e.querySelector('.bovenregel hmy-pill')?.innerText,
            e.querySelector('.onderregel .locatie')?.innerText, e.classList.contains('les')]));
    }""")


def _lessons(columns, monday):
    rows = []
    for index, column in enumerate(columns):
        day = monday + timedelta(days=index)
        for subject, badge, room, lesson in column:
            time = re.search(r"(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)", (badge or "").strip())
            if not time or not subject:
                continue
            row = {"subject": _clean(subject), "when": f"{day.isoformat()} {time[0].zfill(5)}"}
            if room and lesson:
                row["room"] = _clean(room)
            rows.append(row)
    return rows


def _same_date(value, day):
    weekdays = "maandag dinsdag woensdag donderdag vrijdag zaterdag zondag".split()
    months = "januari februari maart april mei juni juli augustus september oktober november december".split()
    label = value.casefold().replace(".", "").replace(",", "").split()
    if len(label) == 4 and label[-1] == str(day.year):
        label.pop()
    wd = weekdays[day.weekday()]
    month = months[day.month-1]
    names = {wd, wd[:2]}
    delta = (day - datetime.now(ZoneInfo("Europe/Amsterdam")).date()).days
    if delta in (-1, 0, 1):
        names.add({-1: "gisteren", 0: "vandaag", 1: "morgen"}[delta])
    return (len(label) == 3 and label[0] in names and label[1] in (str(day.day), f"{day.day:02d}")
            and (label[2] in (month, month[:3]) or (day.month == 9 and label[2] == "sept")))


def _description(page, student, item, day):
    subject = item.locator(".info .titel").inner_text(timeout=1200).strip()
    if not subject or not _open_description(page, student, item):
        return None
    panel = page.locator("sl-sidebar sl-studiewijzer-item-detail:visible")
    try:
        panel.locator(".informatie .datum span").wait_for(timeout=2500)
        if not student_visible(page, student) or panel.locator(".header .titel").inner_text().strip() != subject:
            return None
        date = panel.locator(".informatie .datum span:visible").inner_text(timeout=1500)
        if not _same_date(date, day):
            return None
        kind = panel.locator(".informatie .type .omschrijving:visible").inner_text(timeout=1500)
        title = panel.locator(".onderwerp p:visible").all_inner_texts()
        details = panel.locator(".inhoud .omschrijving sl-html-content:visible").all_inner_texts()
        text = _clean(" • ".join(dict.fromkeys(t.strip() for t in title + details if t.strip())), 1200)
        if not text or not kind:
            return None
        return {"subject": _clean(subject), "when": day.isoformat(), "kind": _clean(kind), "detail": text}
    finally:
        if panel.count() == 1 and student_visible(page, student):
            panel.locator(".header i.sluiten").click(timeout=1500)
            panel.wait_for(state="hidden", timeout=1500)


def _tasks(page, student, monday, count):
    rows = []
    days = page.locator("sl-rooster-week-header .dagen .dag")
    popup = page.locator("sl-popup sl-rooster-huiswerk-dropdown-items:visible")
    for index in range(count):
        day = days.nth(index)
        labels = day.locator("sl-rooster-huiswerk-stack .card.dagitems p.text").all_inner_texts()
        if not labels:
            continue
        counter = re.fullmatch(r"(\d+)/(\d+) (?:taak|taken)", labels[0].strip())
        if not counter or len(labels) != 1:
            return None
        pending = int(counter[2]) - int(counter[1])
        if not 0 <= pending <= 20 or len(rows) + pending > 24:
            return None
        for position in range(pending):
            if not _open_tasks(page, student, day):
                return None
            popup.wait_for(timeout=2000)
            items = popup.locator("sl-studiewijzer-item:not(.afgevinkt)")
            if items.count() != pending:
                return None
            row = _description(page, student, items.nth(position), monday + timedelta(days=index))
            if not row:
                return None
            rows.append(row)
    return rows


def _calendar(page, student):
    today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    monday = today - timedelta(days=today.weekday())
    page.locator("sl-rooster-week sl-rooster-item").first.wait_for(timeout=4500)
    columns = _week_columns(page, monday)
    if not columns or not student_visible(page, student):
        return {}
    result = {"lessons": _lessons(columns, monday)}
    try:
        tasks = _tasks(page, student, monday, len(columns))
        if tasks is not None:
            result["work"] = tasks
    except Exception:
        pass
    return result


def _visible_fields(items, selectors):
    return items.evaluate_all("""(items,selectors) => items.map(e => selectors.map(s => {
        const matches = [...e.querySelectorAll(s)].filter(t =>
            t.getClientRects().length && getComputedStyle(t).visibility === 'visible');
        return matches.length === 1 ? matches[0].innerText : null;
    }))""", selectors)


def _results(page, student):
    rows = []
    items = page.locator("sl-laatsteresultaten sl-laatste-resultaat-item:visible")
    try:
        if not items.count():
            _open_result_tab(page, student, "Laatste cijfers")
        items.first.wait_for(timeout=3500)
        if not student_visible(page, student):
            return {}
        for subject, result, weight, subtitle in _visible_fields(items, [
                ".details .titel", ".wegingcijfer .cijfer", ".wegingcijfer .weging", ".details .subtitel"]):
            if not subject or not result or result.strip() in ("-", "–"):
                continue
            row = _ResultRow(subject=_clean(subject), result=_clean(result))
            if weight:
                row["weight"] = _clean(weight)
            if subtitle:
                label, _, title = subtitle.partition("•")
                date = label.strip()
                if title.strip():
                    row.title_digest = _digest(_clean(title, 180).casefold())
                if re.fullmatch(r"\d{1,2}\s+[a-zA-Z.]+(?:\s+\d{4})?", date):
                    row["when"] = date
            rows.append(row)
    except Exception:
        pass
    if not student_visible(page, student):
        return {}
    try:
        items = page.locator("sl-vakgemiddelden sl-vakgemiddelde-item:visible")
        if not items.count():
            _open_result_tab(page, student, "Vakgemiddelden")
        items.first.wait_for(timeout=3500)
        if not student_visible(page, student):
            return {}
        averages = _visible_fields(items, [".vak > span", ".gemiddelde .cijfer"])
        for name, value in averages:
            if not name or not value or value.strip() in ("-", "–"):
                continue
            subject = _clean(name)
            if sum(1 for n, _ in averages if n and _clean(n).casefold() == subject.casefold()) != 1:
                continue
            matching = [r for r in rows if r["subject"].casefold() == subject.casefold()]
            for row in matching:
                row["average"] = _clean(value)
            if not matching:
                rows.append({"subject": subject, "average": _clean(value)})
    except Exception:
        pass
    return {"grades": rows} if rows else {}


def _parent_section(page, student, label):
    return _calendar(page, student) if label == "Rooster" else _results(page, student)


def _parent_view(page, student):
    result = {"sections": []}
    for label in ("Rooster", "Cijfers"):
        try:
            if not _open_parent_tab(page, student, label):
                continue
            sections = _parent_section(page, student, label)
            if not student_visible(page, student):
                return {}
            for name, rows in sections.items():
                if valid_snapshot({"sections": [name], name: rows}):
                    result["sections"].append(name)
                    result[name] = rows
        except Exception:
            continue
    return result if student_visible(page, student) else {}


def read_student(page, cfg):
    student = cfg.get("portal_name") or cfg["student"]
    if (urlsplit(page.url).hostname == "leerling.somtoday.nl" and
            page.locator("sl-header.verzorger:visible").count() == 1):
        return _parent_view(page, student)
    result = {"sections": []}
    for section in LABELS:
        if not student_visible(page, student):
            return {}
        try:
            rows = read_section(page, section, student)
        except Exception:
            continue
        if rows:
            result["sections"].append(section)
            result[section] = rows
    return result if student_visible(page, student) else {}


def refresh(cfg):
    """Use a separate local profile, never a user's default browser or a shared Eva session."""
    from importlib import import_module
    sync_playwright = import_module("playwright.sync_api").sync_playwright

    root = Path(cfg["directory"])
    cfg = {**cfg, "login": login_generation(root)}
    profile = root / "profile"
    if not profile.is_dir() or profile.is_symlink() or (profile / "SingletonLock").is_symlink():
        publish(root, cfg, {}, datetime.now(UTC))
        return
    result = {}
    try:
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile, channel="chromium", headless=True, chromium_sandbox=True, accept_downloads=False,
                args=["--disable-sync", "--disable-breakpad", "--disable-crash-reporter"],
                locale="nl-NL", timezone_id="Europe/Amsterdam",
            )
            try:
                result = read_portal(context, cfg)
            finally:
                context.close()
    except Exception:
        result = {}
    publish(root, cfg, result, datetime.now(UTC))


if __name__ == "__main__":
    import sys

    refresh(json.load(sys.stdin))
