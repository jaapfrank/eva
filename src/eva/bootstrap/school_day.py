"""Read the latest checked school snapshot for the enrolled person and explicitly enabled wall display."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import json
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo


def school_config():
    file = os.environ.get("EVA_FAMILY_LIFE_FILE")
    if not file:
        return None
    target = json.loads(Path(file).read_bytes()).get("school")
    if not target or target.get("enabled") is not True:
        return None
    if not all(isinstance(target.get(k), str) and target[k].strip()
               for k in ("principal", "binding", "directory", "student")):
        return None
    return target


def snapshot(member, now):
    """No browser on the reply path. Failure, switched profiles and stale imports fail closed."""
    try:
        cfg = school_config()
        if not cfg or (cfg["principal"], cfg["binding"], cfg["student"].casefold()) != (
                member[1], member[4], member[2].casefold()):
            return None
        root = Path(cfg["directory"])
        profile = root / "profile"
        if (cfg.get("sync") is not True or not root.is_absolute() or root.is_symlink()
                or root.stat().st_mode & 0o077 or not profile.is_dir() or profile.is_symlink()
                or (profile / "SingletonLock").is_symlink()):
            return {}
        path = root / "school.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_size > 131072:
            return {}
        from eva.adapters.connectors.somtoday import login_generation, selection_digest
        doc = json.loads(path.read_bytes())
        if doc.get("login") != login_generation(root) or doc.get("selection") != selection_digest(cfg):
            return {}
        if (doc.get("source") != "Somtoday" or doc.get("status") != "ok"
                or any(doc.get(k) != cfg[k] for k in ("principal", "binding", "student"))):
            return {}
        when = datetime.fromisoformat(doc["checked_at"])
        if not timedelta() <= now.astimezone(UTC) - when <= timedelta(minutes=90):
            return {}
        from eva.adapters.connectors.somtoday import valid_snapshot
        return doc if valid_snapshot(doc) else {}
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


_ZONE = ZoneInfo("Europe/Amsterdam")
_MONTHS = "januari februari maart april mei juni juli augustus september oktober november december".split()
_DAYS = "maandag dinsdag woensdag donderdag vrijdag zaterdag zondag".split()


def _school_time(raw, checked):
    """Sort only recognizable portal dates. Never rewrite a displayed date."""
    day = checked.date()
    text = " ".join(raw.casefold().split())
    hour = minute = None
    clock = re.search(r"\s([01]?[0-9]|2[0-3])[:.]([0-5][0-9])(?:\s*[-–]\s*(?:[01]?[0-9]|2[0-3])[:.][0-5][0-9])?$", text)
    if clock:
        text = text[:clock.start()]
        hour, minute = map(int, clock.groups())
    weekday, _, rest = text.partition(" ")
    label = weekday.rstrip(".,")
    expected = next((i for i, d in enumerate(_DAYS) if label in (d, d[:2])), None)
    if expected is not None:
        text = rest
    try:
        if text in ("vandaag", "morgen", "overmorgen"):
            date = day + timedelta(days=("vandaag", "morgen", "overmorgen").index(text))
        elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            date = datetime.strptime(text, "%Y-%m-%d").date()
        else:
            match = re.fullmatch(r"([0-9]{1,2})[-/ ]([a-z]+\.?|[0-9]{1,2})(?:[-/ ]([0-9]{4}))?", text)
            if not match:
                return None
            dd, mm, yyyy = match.groups()
            month = int(mm) if mm.isdigit() else next(
                (i for i, m in enumerate(_MONTHS, 1) if mm.rstrip(".") in (m, m[:3])), 0)
            year = int(yyyy) if yyyy else day.year + (day.month == 12 and month == 1) - (day.month == 1 and month == 12)
            date = day.replace(year=year, month=month, day=int(dd))
            if not yyyy and abs((date - day).days) > 31:
                return None
        if expected is not None and date.weekday() != expected:
            return None
        return date, None if hour is None or minute is None else hour * 60 + minute
    except (ValueError, OverflowError):
        return None


def _upcoming(rows, checked, now, limit, *, tests=False):
    """Prioritize known upcoming entries. Unknown dates remain available in the full report."""
    dated, unknown = [], []
    for row in rows:
        parsed = _school_time(row["when"], checked)
        if not parsed:
            unknown.append({**row, "date_unverified": True})
            continue
        day, start = parsed
        if day < now.date() or (day == now.date() and start is not None and start < now.hour * 60 + now.minute):
            continue
        key = (day, start if start is not None else 1440)
        dated.append((key, row))
    dated.sort(key=lambda pair: pair[0])
    selected = [row for _, row in dated[:limit]]
    if tests and len(dated) > limit:
        def is_test(row):
            return bool(re.search(r"\b(toets|proefwerk|overhoring|so|pw|tentamen|examen)\b", row["kind"], re.I))
        if not any(map(is_test, selected)):
            test = next((row for _, row in dated[limit:] if is_test(row)), None)
            if test:
                selected[-1] = test
    return (selected + unknown)[:limit]


def active_student(rows, cfg):
    def matches(m):
        return (m.get("status") == "active" and m.get("role") == "gezin"
                and m.get("principal_id") == cfg["principal"]
                and str(m.get("principal_binding_id")) == cfg["binding"]
                and m.get("display_name", "").strip().casefold() == cfg["student"].casefold())
    return sum(matches(m) for m in rows) == 1


def visible_grades(cfg, doc, now):
    from eva.adapters.connectors.somtoday import fresh_grade_indices
    fresh = set(fresh_grade_indices(Path(cfg["directory"]), cfg, doc, now))
    return [dict(row, new=True) if i in fresh else row for i, row in enumerate(doc.get("grades", []))]


def day_facts(member, now):
    doc = snapshot(member, now)
    if doc is None:
        return None
    if not doc:
        return {"source": "Somtoday", "current": False}
    checked = datetime.fromisoformat(doc["checked_at"]).astimezone(_ZONE)
    local = now.astimezone(_ZONE)
    facts = {"source": "Somtoday", "current": True, "at": checked.isoformat(),
            "sections": doc["sections"], "lessons": _upcoming(doc.get("lessons", []), checked, local, 6),
            "work": [_preview(r) for r in _upcoming(doc.get("work", []), checked, local, 8, tests=True)],
            "private_overview": "/school",
            "personal_results": "/cijfers"}
    cfg = school_config()
    if (cfg and cfg.get("share_with_eva") is True and "grades" in doc["sections"]
            and all(doc.get(k) == cfg[k] for k in ("principal", "binding", "student"))):
        rows = visible_grades(cfg, doc, now)
        facts["averages"] = {r["subject"]: r["average"] for r in rows if "average" in r}
        results = sorted((r for r in rows if "result" in r), key=lambda r: not r.get("new"))
        facts["grades"] = [{k: v for k, v in row.items() if k != "average"} for row in results[:25]]
        view = cfg.get("family_view")
        if isinstance(view, str) and view.strip():
            facts["family_view"] = view.strip()[:200]
    return facts


def _grade_request(text):
    """Direct student report, without sending a grade request to a model."""
    text = " ".join(text.casefold().split())
    more = re.fullmatch(r"/cijfers_([0-9]{1,2})_([0-9]{10})_([0-9]{1,3})", text)
    if more:
        return int(more[1]), "", more[2], int(more[3])
    if text == "/cijfers" or text.startswith("/cijfers "):
        return 1, text[8:].strip(), "", 0
    text = text.rstrip("?!")
    match = re.fullmatch(
        r"(?:eva,? )?(?:(?:wat zijn mijn cijfers|laat (?:me )?mijn cijfers zien|mijn cijfers)"
        r"(?: voor (.+))?|(?:hoe sta ik|wat sta ik|welke cijfers heb ik) voor (.+))", text)
    if match:
        return 1, match[1] or match[2] or "", "", 0
    return None


def _grade_pages(rows):
    """Keep the original order within each subject, and each grade on one page."""
    subjects = {}
    for row in rows:
        subjects.setdefault(row["subject"].casefold(), []).append(row)
    pages = [""]
    for key in sorted(subjects):
        group = subjects[key]
        title = group[0]["subject"]
        averages = {r.get("average") for r in group}
        shared = group[0].get("average") if len(averages) == 1 else None
        if shared:
            title += f"  ·  gemiddelde school {shared}"
        for index, row in enumerate(group):
            parts = [row["result"]] if "result" in row else []
            if row.get("weight"):
                parts.append(f'weging {row["weight"]}')
            if row.get("average") and not shared:
                parts.append(f'gemiddelde school {row["average"]}')
            if row.get("when"):
                parts.append(row["when"])
            entry = "\n    " + "  ·  ".join(parts) if parts else ""
            chunk = ("\n\n" + title if index == 0 else "") + entry
            if len((pages[-1] + chunk).encode("utf-16-le")) > 6000:
                pages.append(title + entry)
            else:
                pages[-1] += chunk
    return [page.strip() for page in pages]


def _results(doc, heading, page, subject, stamp, index):
    rows = doc.get("grades", [])
    lines = [heading, "", "RESULTATEN PER VAK"]
    current = str(int(datetime.fromisoformat(doc["checked_at"]).timestamp()))
    if stamp and stamp != current:
        return "\n".join([*lines, "Somtoday is intussen bijgewerkt. Begin opnieuw bij /cijfers."])
    if "grades" not in doc["sections"]:
        return "\n".join([*lines, "Ik kon de cijfers niet controleren."])
    if not rows:
        return "\n".join([*lines, "Geen resultaten zichtbaar bij de laatste controle."])
    names = sorted({row["subject"].casefold() for row in rows})
    if index:
        if index > len(names):
            return "\n".join([*lines, "Kies opnieuw een vak uit /cijfers."])
        subject = names[index-1]
    if subject:
        matching = [r for r in rows if r["subject"].casefold() == subject]
        if not matching:
            choices = ", ".join(sorted({r["subject"] for r in rows}, key=str.casefold))
            return "\n".join([*lines, "Dat vak zie ik hier niet. Kies een vak uit /cijfers.",
                               "Bijvoorbeeld /cijfers " + rows[0]["subject"], choices[:680]])
        rows = matching
        index = names.index(subject) + 1
    pages = _grade_pages(rows)
    if not 1 <= page <= len(pages):
        return "\n".join([*lines, "Die pagina bestaat niet. Begin bij /cijfers."])
    count = sum("result" in row for row in rows)
    summary = "1 zichtbaar resultaat" if count == 1 else f"{count} zichtbare resultaten"
    lines += [summary if count else "Alleen het vakgemiddelde is zichtbaar", "", pages[page-1]]
    if len(pages) > 1:
        lines[3] += f"  ·  pagina {page} van {len(pages)}"
    if page < len(pages):
        lines.append(f"\nVerder met /cijfers_{page+1}_{current}_{index}")
    if not subject and len(names) > 1:
        lines.append("\nEén vak bekijken? Typ /cijfers " + rows[0]["subject"])
    lines.append("\n/school   /huiswerk   /rooster")
    return "\n".join(lines)


def _visible_date(row, checked, local):
    raw = row["when"]
    if row.get("date_unverified"):
        return raw + " (?)"
    if local.date() != checked.date() and re.search(r"\b(vandaag|morgen|overmorgen)\b", raw, re.I):
        parsed = _school_time(raw, checked)
        if not parsed:
            return raw + " (?)"
        return re.sub(r"\b(vandaag|morgen|overmorgen)\b", parsed[0].strftime("%d-%m-%Y"), raw, flags=re.I)
    return raw


def _schedule_page(doc, command, heading, checked, local):
    match = re.fullmatch(r"/(rooster|huiswerk)(?:_(\d{1,2})_(\d{10}))?", command)
    if not match:
        return None
    work = match[1] == "huiswerk"
    key = "work" if work else "lessons"
    stamp = str(int(checked.timestamp()))
    if match[3] and stamp != match[3]:
        return f"{heading}\nSomtoday is intussen bijgewerkt. Begin opnieuw bij /{match[1]}."
    rows = doc.get(key, [])
    if not rows:
        return None
    pages = [[]]
    for row in rows:
        date = _visible_date(row, checked, local)
        if work:
            line = f'{date}  ·  {row["subject"]}  ·  {row["kind"]}\n{row["detail"]}'
        else:
            line = "  ·  ".join(x for x in (date, row["subject"], row.get("room")) if x)
        if len("\n".join([*pages[-1], line]).encode("utf-16-le")) > 6800:
            pages.append([])
        pages[-1].append(line)
    number = int(match[2] or 1)
    if not 1 <= number <= len(pages):
        return f"{heading}\nDie pagina bestaat niet. Begin opnieuw bij /{match[1]}."
    title = "TOETSEN EN HUISWERK" if work else "ROOSTER"
    lines = [heading, "", title, *pages[number-1]]
    if number < len(pages):
        lines.append(f"\nEen deel past op de volgende pagina. Verder met /{match[1]}_{number+1}_{stamp}")
    lines.append("\n/school   /rooster   /huiswerk   /cijfers")
    if work:
        lines.append("Selecteer één opdracht en tik op Beantwoorden om samen te oefenen.")
    return "\n".join(lines)


def _preview(row):
    detail = row["detail"]
    return row if len(detail) <= 220 else {**row, "detail": detail[:219].rstrip() + "…"}


def overview(doc, command, *, now=None):
    """Dates, weights and official results belong to the source. Never invent a mean."""
    if not doc:
        return ("Ik heb nu geen actueel schooloverzicht. Controleer of de aparte Somtoday-sessie "
                "nog is ingelogd. Je kunt ook een uitsnede sturen met als bijschrift ‘schoolwerk’.")
    when = datetime.fromisoformat(doc["checked_at"]).astimezone(ZoneInfo("Europe/Amsterdam"))
    lines = [f"Somtoday  ·  {when:%d-%m om %H.%M}"]
    request = _grade_request(command)
    if request:
        return _results(doc, lines[0], *request)
    local = now.astimezone(_ZONE) if now is not None else when
    schedule = _schedule_page(doc, command, lines[0], when, local)
    if schedule:
        return schedule
    command = command.partition("_")[0]
    partial = False
    if command in {"/school", "/rooster"}:
        lines += ["", "ROOSTER"]
        lessons = doc.get("lessons", [])
        limit = 6
        partial |= len(lessons) > limit
        shown = _upcoming(lessons, when, local, limit)
        for row in shown:
            date = _visible_date(row, when, local)
            lines.append("  ·  ".join(x for x in (date, row["subject"], row.get("room")) if x))
        if "lessons" not in doc["sections"]:
            lines.append("Het rooster is niet beschikbaar.")
        elif not lessons:
            lines.append("Geen lessen zichtbaar in de opgehaalde periode.")
        elif not shown:
            lines.append("Geen komende lessen gevonden. Bekijk /rooster voor de gelezen regels.")
    if command in {"/school", "/huiswerk"}:
        lines += ["", "TOETSEN EN HUISWERK"]
        work = doc.get("work", [])
        limit = 5
        partial |= len(work) > limit
        shown = _upcoming(work, when, local, limit, tests=True)
        for row in shown:
            date = _visible_date(row, when, local)
            lines.append(f'{date}  ·  {row["subject"]}  ·  {row["kind"]}\n{_preview(row)["detail"]}')
        if "work" not in doc["sections"]:
            lines.append("Ik kon het schoolwerk niet controleren.")
        elif not work:
            lines.append("Geen opdrachten zichtbaar in de opgehaalde periode.")
        elif not shown:
            lines.append("Ik zie alleen eerdere data. Kijk bij /huiswerk wat er nog openstaat.")
    if command == "/school":
        lines += ["", "RESULTATEN PER VAK"]
        grades = doc.get("grades", [])
        limit = 6
        partial |= len(grades) > limit
        for row in grades[:limit]:
            parts = [row["subject"]]
            if "result" in row:
                parts.append(row["result"])
            if row.get("weight"):
                parts.append(f'weging {row["weight"]}')
            if row.get("average"):
                parts.append(f'gemiddelde school {row["average"]}')
            if row.get("when"):
                parts.append(row["when"])
            lines.append("  ·  ".join(parts))
        if "grades" not in doc["sections"]:
            lines.append("Ik kon de cijfers niet controleren.")
        elif not grades:
            lines.append("Geen resultaten zichtbaar bij de laatste controle.")
    while len("\n".join(lines).encode("utf-16-le")) > 7200:
        lines.pop()
        partial = True
    if partial:
        lines.append("\nEen deel past hier niet. Bekijk de overige regels in Somtoday.")
    lines.append("\n/rooster   /huiswerk   /cijfers")
    if command in {"/school", "/huiswerk"} and doc.get("work"):
        lines.append("Selecteer één opdracht en tik op Beantwoorden om samen te oefenen.")
    return "\n".join(lines)


def private_report(runtime, turn):
    if turn.audience.kind != "private_person" or not turn.conversation_id.startswith("telegram:"):
        return None
    command = turn.text.strip().casefold()
    request = _grade_request(command)
    if request is None and command != "/school" and not re.fullmatch(
            r"/(?:rooster|huiswerk)(?:_(?:[0-9]{1,2})_[0-9]{10})?", command):
        return None
    from eva.bootstrap.family_life import _member
    from eva.bootstrap.private_followup import guest_present
    try:
        now = datetime.now(UTC)
        if not guest_present():
            member = _member(runtime, turn.principal_id, now, turn)
            if member and member[3] == turn.conversation_id:
                doc = snapshot(member, now)
                if doc is not None:
                    if (request and "cijfers" not in command
                            and not any(r["subject"].casefold() == request[1] for r in doc.get("grades", []))):
                        return None
                    return overview(doc, command, now=now)
    except (ArithmeticError, KeyError, AttributeError, ValueError, TypeError, OSError):
        pass
    if not command.startswith("/") and "cijfers" not in command:
        return None
    return "Er is voor dit gesprek geen persoonlijk schooloverzicht beschikbaar."


def _run_reader(cfg):
    """Run the same installed connector with the optional browser dependency in isolation."""
    import subprocess
    from eva.adapters.connectors import somtoday

    directory = Path(cfg["directory"])
    if not directory.is_absolute() or directory.is_symlink() or directory.stat().st_mode & 0o077:
        return
    child = {k: os.environ[k] for k in ("HOME", "LANG", "USER", "PATH") if k in os.environ}
    subprocess.run([str(directory / "env/bin/python"), "-I", "-B", str(somtoday.__file__)],
                   input=json.dumps(cfg).encode(), cwd=directory, env=child,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=75, check=True)


def school_hook(settings_dir):
    """A bounded refresh on Eva's existing house tick. Never wait for a portal during chat."""
    from threading import Lock, Thread
    from eva.application.household_head_settings import HouseholdHeadSettings
    from eva.bootstrap.private_followup import guest_present
    from eva.adapters.connectors.somtoday import login_generation, publish

    lock = Lock()
    due = last_login = None

    def work(cfg, now):
        nonlocal due
        try:
            rows = HouseholdHeadSettings(settings_dir).status(now=now)["members"]
            if not active_student(rows, cfg):
                publish(Path(cfg["directory"]), cfg, {}, now)
            elif guest_present():
                due = None
            else:
                import fcntl
                root = Path(cfg["directory"])
                fd = os.open(root / "reader.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "r+") as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        due = None
                        return
                    if ((root / "profile" / "SingletonLock").is_symlink()
                            or last_login != login_generation(root) or school_config() != cfg):
                        due = None
                        return
                    _run_reader(cfg)
                    due = now + timedelta(minutes=45)
        except Exception:
            try:
                publish(Path(cfg["directory"]), cfg, {}, now)
            except Exception:
                pass
        finally:
            lock.release()

    def tick(now):
        nonlocal due, last_login
        try:
            cfg = school_config()
            if not cfg or cfg.get("sync") is not True:
                return
            local = now.astimezone(ZoneInfo("Europe/Amsterdam"))
            if not 6 <= local.hour < 22 or lock.locked():
                return
            root = Path(cfg["directory"])
            if not root.is_absolute() or root.is_symlink() or root.stat().st_mode & 0o077:
                return
            login = login_generation(root)
            if (root / "profile" / "SingletonLock").is_symlink():
                # An interactive login owns the profile. Do not start a browser
                # or count this as a completed 45 minute refresh.
                due = None
                return
            if due is not None and now < due and login == last_login:
                return
            if not lock.acquire(blocking=False):
                return
            try:
                last_login = login
                due = now + timedelta(minutes=5)
                Thread(target=work, args=(cfg, now), daemon=True, name="eva-school").start()
            except Exception:
                lock.release()
                raise
        except Exception:
            return
    return tick
