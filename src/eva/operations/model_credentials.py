"""Publish a refresh-token-free model access lease for Eva's hot path."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time

from eva.adapters.credentials.runtime_files import (
    read_private_runtime_file_bytes,
    read_shared_runtime_file_bytes,
)


MODEL_LEASE_OWNER_UID = 1000
EVA_CORE_LEASE_READER_GID = 65532
EVA_CORE_LEASE_DIRECTORY_MODE = 0o2750
EVA_CORE_LEASE_FILE_MODE = 0o640
CODEX_LEASE_READER_GID = 1000
CODEX_LEASE_DIRECTORY_MODE = 0o700
CODEX_LEASE_FILE_MODE = 0o600


class ModelCredentialLeaseError(RuntimeError):
    """The credential authority could not produce a safe access lease."""


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()


def _read_authority_source(path: Path) -> bytes:
    try:
        return read_private_runtime_file_bytes(
            str(path),
            setting_name="model credential source",
            effective_uid=MODEL_LEASE_OWNER_UID,
        )
    except RuntimeError as error:
        raise ModelCredentialLeaseError("model credential source is unavailable") from error


def _open_lease_directory(
    directory: Path, *, reader_gid: int, required_mode: int
) -> int:
    try:
        named = os.lstat(directory)
    except OSError as error:
        raise ModelCredentialLeaseError("model lease directory is unavailable") from error
    if (
        stat.S_ISLNK(named.st_mode)
        or not stat.S_ISDIR(named.st_mode)
        or named.st_uid != MODEL_LEASE_OWNER_UID
        or named.st_gid != reader_gid
        or stat.S_IMODE(named.st_mode) != required_mode
    ):
        raise ModelCredentialLeaseError("model lease directory differs from its contract")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(directory, flags)
    except OSError as error:
        raise ModelCredentialLeaseError("model lease directory is unavailable") from error
    opened = os.fstat(descriptor)
    if (
        (opened.st_dev, opened.st_ino, opened.st_uid, opened.st_gid, opened.st_mode)
        != (named.st_dev, named.st_ino, named.st_uid, named.st_gid, named.st_mode)
    ):
        os.close(descriptor)
        raise ModelCredentialLeaseError("model lease directory changed during preflight")
    return descriptor


def _jwt_expiry_epoch(access_token: str) -> float | None:
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    payload = base64.b64decode(
        parts[1] + "=" * (-len(parts[1]) % 4), altchars=b"-_", validate=True
    )
    claims = json.loads(payload)
    if not isinstance(claims, dict):
        raise ValueError("JWT payload must be an object")
    if "exp" not in claims:
        return None
    expires = claims["exp"]
    if type(expires) not in (int, float) or not math.isfinite(float(expires)):
        raise ValueError("JWT expiry must be a finite number")
    return float(expires)


def _require_unexpired_access_token(access_token: str) -> None:
    """Reject a declared expired JWT; this does not authenticate its claims."""

    try:
        expires = _jwt_expiry_epoch(access_token)
    except (ValueError, UnicodeDecodeError, binascii.Error, OverflowError, RecursionError):
        raise ModelCredentialLeaseError("model access token lifetime is invalid") from None
    if expires is not None and expires <= time.time():
        raise ModelCredentialLeaseError("model access token has expired")


def maybe_refresh_codex_authority(source: Path, *, renew_within_seconds: float = 86400.0) -> bool:
    """Proactively refresh `~/.codex/auth.json` via Codex CLI when expired or within 24h of expiry."""

    if os.name == "nt":
        return False
    try:
        raw = _read_authority_source(source)
        value = json.loads(raw)
    except Exception:
        return False
    tokens = value.get("tokens") if isinstance(value, dict) else None
    if not isinstance(tokens, dict) or not tokens.get("refresh_token"):
        return False
    access_token = tokens.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        return False
    try:
        expires = _jwt_expiry_epoch(access_token)
    except Exception:
        expires = 0.0
    if expires is not None and expires > (time.time() + renew_within_seconds):
        return False

    codex_bin = shutil.which("codex") or "/usr/local/bin/codex"
    if not Path(codex_bin).is_file():
        return False
    codex_home = source.parent
    owner_home = codex_home.parent if codex_home.name == ".codex" else codex_home
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(  # noqa: S603 - pinned local codex binary refreshing owner auth.json
            [codex_bin, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": str(owner_home),
                "CODEX_HOME": str(codex_home),
            },
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(
            json.dumps(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "eva_lease_refresher", "version": "1.0.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        deadline = time.monotonic() + 12.0
        sent_read = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 1 and not sent_read:
                sent_read = True
                proc.stdin.write(json.dumps({"method": "initialized"}) + "\n")
                proc.stdin.write(
                    json.dumps({"id": 2, "method": "account/read", "params": {"refreshToken": True}}) + "\n"
                )
                proc.stdin.flush()
            elif msg.get("id") == 2:
                return "error" not in msg
        return False
    except Exception:
        return False
    finally:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def build_access_lease(source: Path) -> bytes:
    """Strip refresh authority and return one canonical access-only lease."""

    try:
        raw = _read_authority_source(source)
        value = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ModelCredentialLeaseError(
            "model credential source is unavailable"
        ) from error
    # Eva's original Node runtime keeps its OAuth authority flat, whereas the
    # Codex consumer format nests it under ``tokens``.  Both are owner-only
    # sources; the published lease always strips refresh authority.
    tokens = value.get("tokens") if isinstance(value, dict) else None
    if not isinstance(tokens, dict) and isinstance(value, dict):
        tokens = value
    if not isinstance(tokens, dict):
        raise ModelCredentialLeaseError("model credential source has no token set")
    access_token = tokens.get("access_token")
    account_id = tokens.get("account_id")
    if not isinstance(access_token, str) or not access_token:
        raise ModelCredentialLeaseError("model access token is missing")
    if not isinstance(account_id, str) or not account_id:
        raise ModelCredentialLeaseError("model account ID is missing")
    _require_unexpired_access_token(access_token)
    return _canonical(
        {
            "access_token": access_token,
            "account_id": account_id,
            "contract": "EvaModelAccessLease/v1",
            "source_sha256": hashlib.sha256(raw).hexdigest(),
        }
    )


def build_codex_consumer_auth(source: Path) -> bytes:
    """Build the minimal Codex auth shape needed by an access-only consumer."""

    lease = json.loads(build_access_lease(source))
    return _canonical(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "access_token": lease["access_token"],
                "account_id": lease["account_id"],
            },
        }
    )


def _codex_consumer_lock(directory: int, name: str, *, create: bool) -> None:
    """Keep the consumer flock inode stable while auth.json rotates beside it."""

    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    created = False
    try:
        if create:
            try:
                descriptor = os.open(name, flags | os.O_CREAT | os.O_EXCL,
                                     CODEX_LEASE_FILE_MODE, dir_fd=directory)
                created = True
            except FileExistsError:
                descriptor = os.open(name, flags, dir_fd=directory)
        else:
            descriptor = os.open(name, flags, dir_fd=directory)
    except OSError as error:
        raise ModelCredentialLeaseError("Codex consumer lock is unavailable") from error
    try:
        if created:
            os.fchmod(descriptor, CODEX_LEASE_FILE_MODE)
        opened = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_uid != MODEL_LEASE_OWNER_UID
                or opened.st_gid != CODEX_LEASE_READER_GID
                or stat.S_IMODE(opened.st_mode) != CODEX_LEASE_FILE_MODE
                or opened.st_size != 0
                or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino)):
            raise ModelCredentialLeaseError("Codex consumer lock differs from its contract")
        if created:
            os.fsync(descriptor)
            os.fsync(directory)
    finally:
        os.close(descriptor)


def check_codex_consumer_auth(target: Path) -> None:
    """Check the prepublished access-only lease and lock without changing either."""

    directory = _open_lease_directory(target.parent, reader_gid=CODEX_LEASE_READER_GID,
                                     required_mode=CODEX_LEASE_DIRECTORY_MODE)
    try:
        _codex_consumer_lock(directory, target.with_suffix(".lock").name, create=False)
        raw = read_shared_runtime_file_bytes(
            str(target), setting_name="Codex consumer auth", owner_uid=MODEL_LEASE_OWNER_UID,
            reader_gid=CODEX_LEASE_READER_GID, required_mode=CODEX_LEASE_FILE_MODE,
        )
        value = json.loads(raw)
        tokens = value.get("tokens") if isinstance(value, dict) else None
        if (not isinstance(tokens, dict) or value.get("auth_mode") != "chatgpt"
                or set(value) != {"auth_mode", "tokens"}
                or set(tokens) != {"access_token", "account_id"}
                or any(not isinstance(tokens[key], str) or not tokens[key] for key in tokens)):
            raise ModelCredentialLeaseError("Codex consumer auth differs from its contract")
        _require_unexpired_access_token(tokens["access_token"])
    except (RuntimeError, ValueError, UnicodeDecodeError) as error:
        raise ModelCredentialLeaseError("Codex consumer lease is unavailable") from error
    finally:
        os.close(directory)


def _publish_bytes(
    lease: bytes,
    target: Path,
    *,
    reader_gid: int,
    directory_mode: int,
    file_mode: int,
    consumer_lock_name: str | None = None,
) -> bool:
    directory = _open_lease_directory(
        target.parent, reader_gid=reader_gid, required_mode=directory_mode
    )
    temporary_name = f".model-lease-{secrets.token_hex(16)}.tmp"
    descriptor: int | None = None
    try:
        if consumer_lock_name is not None:
            _codex_consumer_lock(directory, consumer_lock_name, create=True)
        try:
            current = read_shared_runtime_file_bytes(
                str(target),
                setting_name="model access lease",
                owner_uid=MODEL_LEASE_OWNER_UID,
                reader_gid=reader_gid,
                required_mode=file_mode,
            )
        except RuntimeError:
            current = None
        if current == lease:
            return False
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(temporary_name, flags, file_mode, dir_fd=directory)
        os.fchmod(descriptor, file_mode)
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != MODEL_LEASE_OWNER_UID
            or metadata.st_gid != reader_gid
            or stat.S_IMODE(metadata.st_mode) != file_mode
        ):
            raise ModelCredentialLeaseError("model lease temp file differs from its contract")
        offset = 0
        while offset < len(lease):
            offset += os.write(descriptor, lease[offset:])
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(
            temporary_name,
            target.name,
            src_dir_fd=directory,
            dst_dir_fd=directory,
        )
        os.fsync(directory)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(temporary_name, dir_fd=directory)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory)
    return True


def publish_access_lease(source: Path, target: Path) -> bool:
    """Atomically publish changed lease bytes; return whether bytes changed."""

    return _publish_bytes(
        build_access_lease(source),
        target,
        reader_gid=EVA_CORE_LEASE_READER_GID,
        directory_mode=EVA_CORE_LEASE_DIRECTORY_MODE,
        file_mode=EVA_CORE_LEASE_FILE_MODE,
    )


def publish_codex_consumer_auth(source: Path, target: Path) -> bool:
    """Publish an auto-rotating Codex file with no refresh authority."""

    return _publish_bytes(
        build_codex_consumer_auth(source),
        target,
        reader_gid=CODEX_LEASE_READER_GID,
        directory_mode=CODEX_LEASE_DIRECTORY_MODE,
        file_mode=CODEX_LEASE_FILE_MODE,
        consumer_lock_name=target.with_suffix(".lock").name,
    )


def publish_unavailable_lease(target: Path, *, lease_format: str = "eva-lease") -> bool:
    """Revoke stale access in its existing consumer directory without touching its lock."""

    if lease_format == "eva-lease":
        reader_gid, directory_mode, file_mode = (
            EVA_CORE_LEASE_READER_GID, EVA_CORE_LEASE_DIRECTORY_MODE, EVA_CORE_LEASE_FILE_MODE
        )
    elif lease_format == "codex-consumer":
        reader_gid, directory_mode, file_mode = (
            CODEX_LEASE_READER_GID, CODEX_LEASE_DIRECTORY_MODE, CODEX_LEASE_FILE_MODE
        )
    else:
        raise ModelCredentialLeaseError("model lease format is unsupported")
    # Revocation replaces only auth bytes. An unsafe lock is never followed,
    # repaired or recreated; valid consumer-held flock inodes remain stable.
    return _publish_bytes(
        _canonical(
            {
                "contract": "EvaModelAccessLeaseUnavailable/v1",
                "state": "source_unavailable",
            }
        ),
        target,
        reader_gid=reader_gid,
        directory_mode=directory_mode,
        file_mode=file_mode,
    )


def install_auth_owner(source: Path, target: Path) -> bool:
    """Validate staged login bytes, then atomically replace the live owner."""

    if source.resolve() == target.resolve():
        raise ModelCredentialLeaseError("staged and live model auth paths must differ")
    raw = _read_authority_source(source)
    build_access_lease(source)
    return _publish_bytes(
        raw,
        target,
        reader_gid=CODEX_LEASE_READER_GID,
        directory_mode=CODEX_LEASE_DIRECTORY_MODE,
        file_mode=CODEX_LEASE_FILE_MODE,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--interval-seconds", type=float, default=2.0)
    parser.add_argument(
        "--format",
        choices=("eva-lease", "codex-consumer"),
        default="eva-lease",
    )
    parser.add_argument("--install-owner", action="store_true")
    parser.add_argument("--once", action="store_true")
    return parser


def main() -> int:
    arguments = _parser().parse_args()
    if not 0.25 <= arguments.interval_seconds <= 60:
        print("model lease interval must be 0.25..60 seconds", file=sys.stderr)
        return 2
    if arguments.install_owner:
        try:
            install_auth_owner(arguments.source, arguments.target)
        except (OSError, ModelCredentialLeaseError) as error:
            print(str(error), file=sys.stderr)
            return 2
        return 0
    stop_requested = False

    def request_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    previous_handlers = {}
    if not arguments.once:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_stop)
    last_refresh_attempt = -9999.0
    try:
        while not stop_requested:
            if not arguments.once and (time.monotonic() - last_refresh_attempt) >= 300.0:
                if maybe_refresh_codex_authority(arguments.source):
                    last_refresh_attempt = time.monotonic()
                else:
                    # Only throttle retries if source actually needed refresh and failed
                    try:
                        build_access_lease(arguments.source)
                    except ModelCredentialLeaseError:
                        last_refresh_attempt = time.monotonic()
            try:
                if arguments.format == "codex-consumer":
                    publish_codex_consumer_auth(arguments.source, arguments.target)
                else:
                    publish_access_lease(arguments.source, arguments.target)
            except ModelCredentialLeaseError as error:
                publish_unavailable_lease(arguments.target, lease_format=arguments.format)
                if arguments.once:
                    print(str(error), file=sys.stderr)
                    return 2
            if arguments.once:
                return 0
            if not stop_requested:
                time.sleep(arguments.interval_seconds)
        return 0
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)



if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "ModelCredentialLeaseError",
    "build_access_lease",
    "build_codex_consumer_auth",
    "check_codex_consumer_auth",
    "install_auth_owner",
    "publish_access_lease",
    "publish_codex_consumer_auth",
    "publish_unavailable_lease",
]
