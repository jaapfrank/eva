"""Somtoday parent portal. Only verified student-specific, visible read-only fields."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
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


def publish(directory, cfg, result, now):
    """Replace even on failure. Never carry a grade or deadline into an unchecked snapshot."""
    data = {"source": "Somtoday", "checked_at": now.astimezone(UTC).isoformat(),
            **{k: cfg[k] for k in ("principal", "binding", "student")}}
    if valid_snapshot(result):
        data.update(status="ok", sections=result["sections"], login=cfg.get("login"), selection=selection_digest(cfg))
        data.update({name: result[name] for name in result["sections"]})
    else:
        data["status"] = "unavailable"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        tmp.write(json.dumps(data, ensure_ascii=False).encode())
    os.replace(tmp.name, directory / "school.json")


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
            row = {"subject": _clean(subject), "result": _clean(result)}
            if weight:
                row["weight"] = _clean(weight)
            if subtitle:
                date = subtitle.split("•")[0].strip()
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
