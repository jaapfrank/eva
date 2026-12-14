"""Read the latest checked school snapshot only for the enrolled person's private chat."""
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
        doc = json.loads(path.read_bytes())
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


def day_facts(member, now):
    doc = snapshot(member, now)
    if doc is None:
        return None
    if not doc:
        return {"source": "Somtoday", "current": False}
    return {"source": "Somtoday", "current": True, "at": doc["checked_at"],
            "sections": doc["sections"], "lessons": doc.get("lessons", [])[:6],
            "work": doc.get("work", [])[:8], "private_overview": "/school",
            "personal_results": "/cijfers"}


def _grade_request(text):
    """Direct student report, without sending a grade request to a model."""
    text = " ".join(text.casefold().split())
    more = re.fullmatch(r"/cijfers_([0-9]{1,2})_([0-9]{10})_([0-9]{1,2})", text)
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
            parts = [row["result"]]
            if row.get("weight"):
                parts.append(f'weging {row["weight"]}')
            if row.get("average") and not shared:
                parts.append(f'gemiddelde school {row["average"]}')
            if row.get("when"):
                parts.append(row["when"])
            entry = "\n    " + "  ·  ".join(parts)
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
    count = len(rows)
    lines += ["1 zichtbaar resultaat" if count == 1 else f"{count} zichtbare resultaten", "", pages[page-1]]
    if len(pages) > 1:
        lines[3] += f"  ·  pagina {page} van {len(pages)}"
    if page < len(pages):
        lines.append(f"\nVerder met /cijfers_{page+1}_{current}_{index}")
    if not subject and len(names) > 1:
        lines.append("\nEén vak bekijken? Typ /cijfers " + rows[0]["subject"])
    lines.append("\n/school   /huiswerk   /rooster")
    return "\n".join(lines)


def overview(doc, command):
    """Dates, weights and official results belong to the source. Never invent a mean."""
    if not doc:
        return ("Ik heb nu geen actueel schooloverzicht. Controleer of de aparte Somtoday-sessie "
                "nog is ingelogd. Je kunt ook een uitsnede sturen met als bijschrift ‘schoolwerk’.")
    when = datetime.fromisoformat(doc["checked_at"]).astimezone(ZoneInfo("Europe/Amsterdam"))
    lines = [f"Somtoday  ·  {when:%d-%m om %H.%M}"]
    request = _grade_request(command)
    if request:
        return _results(doc, lines[0], *request)
    partial = False
    if command in {"/school", "/rooster"}:
        lines += ["", "ROOSTER"]
        lessons = doc.get("lessons", [])
        limit = 20 if command == "/rooster" else 6
        partial |= len(lessons) > limit
        for row in lessons[:limit]:
            lines.append("  ·  ".join(x for x in (row["when"], row["subject"], row.get("room")) if x))
        if "lessons" not in doc["sections"]:
            lines.append("Het rooster is niet beschikbaar.")
        elif not lessons:
            lines.append("Geen lessen zichtbaar in de opgehaalde periode.")
    if command in {"/school", "/huiswerk"}:
        lines += ["", "TOETSEN EN HUISWERK"]
        work = doc.get("work", [])
        limit = 16 if command == "/huiswerk" else 5
        partial |= len(work) > limit
        for row in work[:limit]:
            lines.append(f'{row["when"]}  ·  {row["subject"]}  ·  {row["kind"]}\n{row["detail"]}')
        if "work" not in doc["sections"]:
            lines.append("Ik kon het schoolwerk niet controleren.")
        elif not work:
            lines.append("Geen opdrachten zichtbaar in de opgehaalde periode.")
    if command == "/school":
        lines += ["", "RESULTATEN PER VAK"]
        grades = doc.get("grades", [])
        limit = 6
        partial |= len(grades) > limit
        for row in grades[:limit]:
            parts = [row["subject"], row["result"]]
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
    while len("\n".join(lines)) > 3600:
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
    if request is None and command not in {"/school", "/huiswerk", "/rooster"}:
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
                    return overview(doc, command)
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
    from eva.adapters.connectors.somtoday import publish

    lock = Lock()
    due = None

    def work(cfg, now):
        try:
            rows = HouseholdHeadSettings(settings_dir).status(now=now)["members"]
            def matches(m):
                return (m.get("status") == "active" and m.get("role") == "gezin"
                        and m.get("principal_id") == cfg["principal"]
                        and str(m.get("principal_binding_id")) == cfg["binding"]
                        and m.get("display_name", "").strip().casefold() == cfg["student"].casefold())
            if sum(matches(m) for m in rows) != 1:
                publish(Path(cfg["directory"]), cfg, {}, now)
            elif not guest_present():
                _run_reader(cfg)
        except Exception:
            try:
                publish(Path(cfg["directory"]), cfg, {}, now)
            except Exception:
                pass
        finally:
            lock.release()

    def tick(now):
        nonlocal due
        if due is not None and now < due:
            return
        due = now + timedelta(minutes=5)
        try:
            cfg = school_config()
            if not cfg or cfg.get("sync") is not True:
                return
            local = now.astimezone(ZoneInfo("Europe/Amsterdam"))
            if not 6 <= local.hour < 22 or not lock.acquire(blocking=False):
                return
            try:
                Thread(target=work, args=(cfg, now), daemon=True, name="eva-school").start()
                due = now + timedelta(minutes=45)
            except Exception:
                lock.release()
                raise
        except Exception:
            return
    return tick
