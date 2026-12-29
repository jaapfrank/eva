"""Read the latest checked school snapshot for the enrolled person and explicitly enabled wall display."""
from __future__ import annotations

from datetime import datetime, timedelta, UTC
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo
from eva.application.task_runtime import engine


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


def active_student(rows, cfg):
    return engine().school_active_student(rows, cfg)


def visible_grades(cfg, doc, now):
    from eva.adapters.connectors.somtoday import fresh_grade_indices
    fresh = set(fresh_grade_indices(Path(cfg["directory"]), cfg, doc, now))
    return engine().school_grades(doc, fresh)


def day_facts(member, now):
    doc = snapshot(member, now)
    return None if doc is None else engine().school_facts(doc, now)


def overview(doc, command, *, now=None):
    return engine().school_overview(doc, command, now, False)


def private_report(runtime, turn):
    if turn.audience.kind != "private_person" or not turn.conversation_id.startswith("telegram:"):
        return None
    command = turn.text.strip().casefold()
    if not engine().school_command(command):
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
                    return engine().school_overview(doc, command, now, True)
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
    subprocess.run([str(directory / "env/bin/python"), "-I", "-B", str(somtoday.__file__), str(engine().__file__)],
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
