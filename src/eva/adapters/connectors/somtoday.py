"""Somtoday parent portal. Only verified student-specific, visible read-only fields."""
from __future__ import annotations

from datetime import datetime, UTC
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
        if (name in sections and name not in doc) or not isinstance(rows, list) or len(rows) > 80 or (rows and name not in sections):
            return False
        for row in rows:
            if not isinstance(row, dict) or not required <= row.keys() <= required | optional:
                return False
            for key, text in row.items():
                if (not isinstance(text, str) or not text.strip() or not text.isprintable()
                        or len(text) > (220 if key == "detail" else 60)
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


def publish(directory, cfg, result, now):
    """Replace even on failure. Never carry a grade or deadline into an unchecked snapshot."""
    data = {"source": "Somtoday", "checked_at": now.astimezone(UTC).isoformat(),
            **{k: cfg[k] for k in ("principal", "binding", "student")}}
    if valid_snapshot(result):
        data.update(status="ok", sections=result["sections"], login=cfg.get("login"))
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


def read_student(page, cfg):
    student = cfg.get("portal_name") or cfg["student"]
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
