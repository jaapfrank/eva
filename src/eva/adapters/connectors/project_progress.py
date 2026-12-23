"""Bounded read of an owner-selected local project. No GitHub or network access."""
from __future__ import annotations

from datetime import datetime, UTC, timedelta
from pathlib import Path
import re
import subprocess
from time import monotonic
import unicodedata


def valid_branch(branch):
    return (isinstance(branch, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,150}", branch)
            and ".." not in branch and not branch.endswith(("/", ".")) and "//" not in branch)


def project_progress(project, now, *, historical=None):
    """Report a stale tip separately from a missing checkout. Never promote its parent."""
    if not isinstance(project, dict):
        return None
    try:
        path = Path(project["path"])
        branch = project["branch"]
        label = project["name"].strip()[:60]
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or not (path / ".git").is_dir() or (path / ".git").is_symlink()
                or not valid_branch(branch) or not label):
            return None
        if historical is not None and (not isinstance(historical, str)
                                       or not re.fullmatch(r"[a-f0-9]{12}", historical)):
            return None
        deadline = monotonic() + 0.25

        def git(*args):
            # An invalid .git must not fall through to a containing repository.
            result = subprocess.run([
                "/usr/bin/git", "--no-pager", "--no-replace-objects", "--git-dir", str(path / ".git"),
                "-c", "core.fsmonitor=false", "-c", "log.showSignature=false", *args,
            ], env={"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
                    "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"},
                stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=deadline - monotonic())
            return result.stdout.decode("utf-8").splitlines()

        # Resolve the full, exact local ref once, even if a tag has a lookalike name.
        ref, = git("show-ref", "--hash", "--verify", "refs/heads/" + branch)
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", ref):
            return None
        if historical is not None:
            # Only a previously delivered proposal can request this proof. Never
            # pass a stored abbreviation to git or search other branches.
            matches = [sha for sha in git("log", "-32", "--first-parent", "--format=%H", ref, "--")
                       if sha.startswith(historical) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)]
            if len(matches) != 1:
                return None
            ref = matches[0]
        entries = []
        for line in git("log", "-2", "--first-parent", "--no-decorate", "--format=%H%x00%ct%x00%s", ref, "--"):
            sha, stamp, title = line.split("\0")
            changed = datetime.fromtimestamp(int(stamp), UTC)
            if (not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)
                    or not entries and sha != ref):
                return None
            if not timedelta() <= now - changed < timedelta(days=14):
                if not entries:
                    # Only a registered project view needs a stale status.
                    # Older single-project readers accept fresh evidence or None.
                    if "project_id" in project and historical is None and changed <= now:
                        return {"name": label, "status": "stale", "recent_local_commits": []}
                    return None
                continue
            subject = unicodedata.normalize("NFC", " ".join(title.split()))[:130]
            entries.append({"at": changed.isoformat(), "revision": sha[:12],
                            "subject": "".join(c for c in subject if c.isprintable())})
        if entries:
            return {"name": label, "recent_local_commits": entries}
    except (KeyError, AttributeError, OSError, TypeError, ValueError, OverflowError,
            RuntimeError, subprocess.SubprocessError):
        return None
    return None
