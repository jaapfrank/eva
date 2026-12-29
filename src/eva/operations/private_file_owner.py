"""Private runtime files and durable host receipts."""

from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
from tempfile import mkstemp
from typing import Literal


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


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def replace_private_bytes(
    path: Path, raw: bytes, *,
    sync: Literal["required", "best_effort"] | None = None,
    inherit_owner: bool = False,
) -> None:
    """Replace runtime state in the same directory. Durable receipts use write_private_receipt."""
    fd, temp = mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(temp)
    try:
        with os.fdopen(fd, "wb") as stream:
            with suppress(OSError):
                os.chmod(tmp, 0o600)
            if inherit_owner:
                inherit_existing_owner(tmp, path, path.parent)
            stream.write(raw)
            stream.flush()
            if sync == "required":
                os.fsync(stream.fileno())
            elif sync == "best_effort":
                with suppress(OSError):
                    os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_private_state(path: Path, data: bytes, *, inherit_owner: bool = False) -> None:
    if path.is_symlink():
        raise PermissionError(f"Refusing to write symlink: {path}")
    ensure_private_dir(path.parent)
    replace_private_bytes(path, data, sync="best_effort", inherit_owner=inherit_owner)


def write_private_readonly(path: Path, content: str) -> None:
    """Create a fresh UTF-8 token or catalog without replacing an earlier file."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content.encode("utf-8"))
        stream.flush()
        os.fsync(fd)
    path.chmod(0o400)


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
