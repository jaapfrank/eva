"""Aggregate output metadata from one explicitly selected, flat project directory."""
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import stat


def project_outputs(project, now):
    """No traversal, filenames, file reads, or inference that a task succeeded."""
    try:
        folder = Path(project["path"])
        if (project["kind"] != "outputs" or not folder.is_absolute()
                or folder.parent == folder or folder.resolve(strict=True) != folder):
            return None
        name = project["name"].strip()[:60]
        if not name or not project["project_id"]:
            return None
        count, last = 0, None
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(fd) as entries:
                for index, entry in enumerate(entries):
                    # Don't report partial counts or let a huge folder occupy a turn.
                    if index >= 128:
                        return None
                    if entry.name.startswith("."):
                        continue
                    meta = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(meta.st_mode) or not meta.st_size:
                        continue
                    stamp = datetime.fromtimestamp(meta.st_mtime, UTC)
                    if stamp > now:
                        return None
                    last = max(last or stamp, stamp)
                    count += 1
        finally:
            os.close(fd)
        return {"project_id": project["project_id"], "name": name, "kind": "outputs",
                "status": "recent" if last and now - last < timedelta(days=14) else "stale",
                "last_change": last.isoformat() if last else None, "output_count": count,
                "is_execution_permission": False}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError):
        return None
