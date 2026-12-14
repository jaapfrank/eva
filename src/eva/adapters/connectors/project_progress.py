"""Bounded read of an owner-selected local project. No GitHub or network access."""
from __future__ import annotations

from datetime import datetime, UTC, timedelta
from pathlib import Path
import re
import subprocess


def project_progress(project, now, *, historical=None):
    if not isinstance(project, dict):
        return None
    try:
        path = Path(project["path"])
        branch = project["branch"]
        label = project["name"].strip()[:60]
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or not (path / ".git").is_dir() or (path / ".git").is_symlink()
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,150}", branch)
                or ".." in branch or not label):
            return None
        # The trusted local setting supplies the exact checkout and ref. No
        # user/model arguments, checkout operations, hooks, patches or remotes.
        def log(ref, *args):
            result = subprocess.run([
                "/usr/bin/git", "--no-pager", "--no-replace-objects", "-C", str(path),
                "-c", "core.fsmonitor=false", "-c", "log.showSignature=false",
                "log", "--no-decorate", *args, ref, "--",
            ], env={"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
                    "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"},
                stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=0.25)
            return result.stdout.decode("utf-8").splitlines()

        ref = "refs/heads/" + branch
        if historical is not None:
            # Only a previously delivered proposal can request this proof. Never
            # pass a stored abbreviation to git or search other branches.
            if not isinstance(historical, str) or not re.fullmatch(r"[a-f0-9]{12}", historical):
                return None
            matches = [sha for sha in log(ref, "-32", "--first-parent", "--format=%H")
                       if sha.startswith(historical) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)]
            if len(matches) != 1:
                return None
            ref = matches[0]
        entries = []
        for line in log(ref, "-2", "--format=%H%x00%ct%x00%s"):
            sha, stamp, title = line.split("\0")
            changed = datetime.fromtimestamp(int(stamp), UTC)
            if (not re.fullmatch(r"[0-9a-f]{40,64}", sha)
                    or not timedelta() <= now - changed < timedelta(days=14)):
                continue
            entries.append({"at": changed.isoformat(), "revision": sha[:12],
                            "subject": " ".join(title.split())[:130]})
        if entries and (historical is None or entries[0]["revision"] == historical):
            return {"name": label, "recent_local_commits": entries}
    except (KeyError, AttributeError, OSError, TypeError, ValueError, OverflowError, subprocess.SubprocessError):
        return None
    return None
