"""Keep the service user as owner when root rewrites a private runtime file (never lock Core out)."""

from __future__ import annotations

import os
from pathlib import Path


def inherit_existing_owner(tmp_path: Path, target: Path, parent: Path) -> None:
    """When running as root, give `tmp_path` the owner/group of the file it replaces (else of its directory)."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return
    try:
        ref = (target if target.exists() else parent).stat()
        os.chown(tmp_path, ref.st_uid, ref.st_gid)
    except OSError:
        pass
