"""Owner-only artifact storage for the local installer authority."""

from __future__ import annotations

from contextlib import suppress
import hmac
import os
from pathlib import Path
import stat
import tempfile

from eva.operations.identity_pack_lifecycle import IdentityPackLifecycleError
from eva.operations.private_file_owner import create_private_fd, sync_directory, write_and_close

_MAX_ARTIFACT_BYTES = 65_536


def private_file_metadata(
    path: Path, *, label: str, limit: int, minimum: int = 0,
    error: type[Exception] = IdentityPackLifecycleError,
) -> os.stat_result:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise error(f"{label} is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & 0o077
        or metadata.st_nlink != 1
        or not minimum <= metadata.st_size <= limit
    ):
        raise error(f"{label} is not a private regular file")
    return metadata


def read_private_artifact(path: Path, *, label: str) -> bytes:
    # The wizard retains up to 20 complete profile snapshots in one history.
    # Atomic replacement validates the previous file through this same reader.
    limit = 20 * _MAX_ARTIFACT_BYTES if path.name == "living-undo.json" else _MAX_ARTIFACT_BYTES
    private_file_metadata(path, label=label, limit=limit)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            raw = handle.read(limit + 1)
    except OSError as exc:
        raise IdentityPackLifecycleError(f"{label} is unavailable") from exc
    if len(raw) > limit:
        raise IdentityPackLifecycleError(f"{label} is too large")
    return raw


def write_private_once(path: Path, raw: bytes) -> bool:
    """Write exact bytes once; an identical retained artifact is idempotent."""

    try:
        descriptor = create_private_fd(path)
    except FileExistsError:
        retained = read_private_artifact(path, label="installer identity artifact")
        if not hmac.compare_digest(retained, raw):
            raise IdentityPackLifecycleError("installer identity artifact conflicts")
        return True
    except OSError as exc:
        raise IdentityPackLifecycleError(
            "installer identity artifact write failed"
        ) from exc
    try:
        write_and_close(descriptor, raw)
        sync_directory(path.parent)
    except OSError as exc:
        with suppress(OSError):
            path.unlink()
        raise IdentityPackLifecycleError(
            "installer identity artifact write failed"
        ) from exc
    return False


def atomic_write_private(path: Path, raw: bytes) -> None:
    temporary: str | None = None
    if path.exists() or path.is_symlink():
        read_private_artifact(path, label="installer identity workflow")
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=".installer-identity-", dir=path.parent
        )
        write_and_close(descriptor, raw, set_mode=True)
        os.replace(temporary, path)
        temporary = None
        sync_directory(path.parent)
    except OSError as exc:
        if temporary is not None:
            with suppress(OSError):
                os.unlink(temporary)
        raise IdentityPackLifecycleError(
            "installer identity workflow write failed"
        ) from exc


__all__ = ["private_file_metadata", "atomic_write_private", "read_private_artifact", "write_private_once"]
