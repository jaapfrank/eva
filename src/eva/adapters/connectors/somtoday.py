"""Somtoday parent portal. Only verified student-specific, visible read-only fields."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

if __package__:
    from eva.application.task_runtime import engine
    from eva.adapters.connectors import somtoday_snapshot as _snapshot
else:
    # The browser-only interpreter runs this file with -I and no Eva package.
    # Load the installed sibling directly, never search the profile directory.
    from functools import cache
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location("somtoday_snapshot", Path(__file__).with_name("somtoday_snapshot.py"))
    if spec is None or spec.loader is None:
        raise ImportError("Somtoday snapshot module unavailable")
    _snapshot = module_from_spec(spec)
    spec.loader.exec_module(_snapshot)

    @cache
    def engine():
        import sys

        if sys.implementation.name != "cpython" or sys.version_info < (3, 12):
            raise ImportError("Somtoday requires CPython 3.12 or later")
        if len(sys.argv) > 1:
            path = Path(sys.argv[1])
            if (not path.is_absolute() or path.name.split(".")[0] != "eva_dialogue_rs"
                    or path.suffix not in (".so", ".pyd")):
                raise ImportError("Invalid Somtoday extension path")
            native = spec_from_file_location("eva_dialogue_rs", path)
            if native is None or native.loader is None:
                raise ImportError("Somtoday extension unavailable")
            backend = module_from_spec(native)
            native.loader.exec_module(backend)
        else:
            from importlib import import_module
            backend = import_module("eva_dialogue_rs")
        if getattr(backend, "INTERFACE_VERSION", None) != 2 or not all(
            callable(getattr(backend, "somtoday_" + fn, None))
            for fn in ("origin", "table", "read", "week", "lessons", "date", "task", "pending", "grades")
        ):
            raise ImportError("Incompatible Somtoday extension")
        return backend

# Keep the same entry points for the parent process and the isolated reader.
FIELDS = _snapshot.FIELDS
_HISTORY = _snapshot._HISTORY
login_generation = _snapshot.login_generation
selection_digest = _snapshot.selection_digest
valid_snapshot = _snapshot.valid_snapshot
publish = _snapshot.publish
fresh_grade_indices = _snapshot.fresh_grade_indices


class _ResultRow(dict):
    # This attribute is transient. Neither a test title nor its hash enters school.json.
    title_digest = ""


def portal(url):
    return engine().somtoday_origin(urlsplit(url))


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
    return engine().somtoday_table(globals(), section, headers, rows)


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


def _open_detail(page, student, control):
    if control.count() != 1 or not student_visible(page, student):
        return False
    control.click(timeout=2000)
    return True


def _open_tasks(page, student, day):
    card = day.locator("sl-rooster-huiswerk-stack .card.dagitems:visible")
    return _open_detail(page, student, card)


def _open_description(page, student, item):
    title = item.locator(".info .titel:visible")
    return _open_detail(page, student, title)


def _open_result_tab(page, student, label):
    tab = page.locator("sl-cijfers hmy-tab:visible, sl-cijfers hmy-switch:visible").get_by_text(
        label, exact=True)
    return _open_detail(page, student, tab)


def _clean(text, limit=60):
    # Keep visible school text only. Never copy contact, media or document links.
    text = " ".join(text.replace("\u200b", "").replace("\xad", "").split())
    text = re.sub(r"(?i)\S*(?:https?[:/]|@|www\.|\d{9,}|[a-z0-9_-]{40})\S*", "…", text)
    if not text.isprintable():
        text = "".join(c for c in text if c.isprintable())
    return text if len(text) <= limit else text[:limit-1].rstrip() + "…"


def _week_columns(page, monday):
    header = page.locator("sl-rooster-week-header")
    week = header.locator(".weeknummer")
    week.get_by_text(re.compile(rf"^Week\s+0?{monday.isocalendar().week}$", re.I)).wait_for(timeout=3500)
    days = header.locator(".dagen .dag")
    numbers = days.locator("span.nummer").all_inner_texts()
    if not engine().somtoday_week(numbers, monday, timedelta):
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


_CLOCK = re.compile(r"(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
_COUNTER = re.compile(r"(\d+)/(\d+) (?:taak|taken)")
_GRADE_DATE = re.compile(r"\d{1,2}\s+[a-zA-Z.]+(?:\s+\d{4})?")


def _lessons(columns, monday):
    return engine().somtoday_lessons(globals(), columns, monday)


def _same_date(value, day):
    delta = (day - datetime.now(ZoneInfo("Europe/Amsterdam")).date()).days
    return engine().somtoday_date(value, day, delta)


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
        return engine().somtoday_task(_clean, subject, day, kind, title + details)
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
        pending = engine().somtoday_pending(_COUNTER, labels, len(rows))
        if pending is None:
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
        recent = _visible_fields(items, [
                ".details .titel", ".wegingcijfer .cijfer", ".wegingcijfer .weging", ".details .subtitel"])
        engine().somtoday_grades(globals(), rows, recent, False)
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
        engine().somtoday_grades(globals(), rows, averages, True)
    except Exception:
        pass
    return {"grades": rows} if rows else {}


def read_student(page, cfg):
    student = cfg.get("portal_name") or cfg["student"]
    parent = (urlsplit(page.url).hostname == "leerling.somtoday.nl" and
              page.locator("sl-header.verzorger:visible").count() == 1)
    return engine().somtoday_read(globals(), page, student, parent)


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

    engine()
    refresh(json.load(sys.stdin))
