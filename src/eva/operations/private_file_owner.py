"""Private runtime files and durable host receipts."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import mkstemp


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


def write_private_receipt(path: Path, raw: bytes, *, initial: bool = False) -> None:
    """Publish complete 0600 records, without overwriting an initial claim."""
    fd, temp = mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if initial:
            os.link(temp, path)  # Atomic no-replace, even for competing writers.
        else:
            os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
