"""Atomic replacement and advisory locks for existing private state formats."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import stat
from tempfile import mkstemp
from io import BufferedReader
from typing import Iterator, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows preflight
    fcntl = None  # type: ignore[assignment]


def private_directory(directory: Path, *, tighten: bool = True) -> None:
    """Never follow a symlink when enforcing permissions on the state directory."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        if directory == directory.parent:
            raise
        # pathlib's parents=True would create intermediate directories with
        # the default mode. Do not chmod existing application ancestors.
        private_directory(directory.parent, tighten=False)
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise PermissionError("private state directory must be a real directory")
    if tighten and info.st_mode & 0o077:
        if hasattr(os, "fchmod") and hasattr(os, "O_DIRECTORY"):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fchmod(fd, 0o700)
            finally:
                os.close(fd)
        else:
            directory.chmod(0o700)


@contextmanager
def private_lock(path: Path, *, shared: bool = False, tighten: bool = True) -> Iterator[None]:
    private_directory(path.parent, tighten=tighten)
    if path.is_symlink():
        raise PermissionError("refusing symlinked lock file")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError("private lock must be a regular file with one link")
        if hasattr(os, "fchmod") and stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def private_reader(path: Path, maximum: int) -> Iterator[BufferedReader]:
    """Bound reads to a regular owner-only file, even if a path is replaced."""
    if path.is_symlink():
        raise PermissionError("refusing symlinked private file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > maximum or info.st_nlink != 1
                or (hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise ValueError("invalid private file")
        yield stream


def read_private_bytes(path: Path, maximum: int) -> bytes:
    with private_reader(path, maximum) as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > maximum:
            raise ValueError("oversized private file")
        raw = stream.read(size)
        if len(raw) != size or stream.read(1):
            raise ValueError("private file changed during read")
        return raw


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


def replace_private_bytes(
    path: Path, raw: bytes, *,
    sync: Literal["required", "best_effort"] | None = None,
    inherit_owner: bool = False,
    reject_symlink: bool = False,
) -> None:
    """Replace runtime state in the same directory. Durable receipts use write_private_receipt."""
    fd, temp = mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(temp)
    try:
        with os.fdopen(fd, "wb") as stream:
            if sync == "required" and hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            else:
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
        if reject_symlink and path.is_symlink():
            raise PermissionError("refusing symlinked state file")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
