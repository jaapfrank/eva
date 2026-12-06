"""Private host IPC for Pocket approval; no database or cookie crosses this boundary."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import stat
from threading import BoundedSemaphore, Thread
from uuid import UUID

from eva.application.pocket_browser import PocketBrowserRejected
from eva.contracts.base import JsonValue
from eva.operations.appliance_pocket_pairing import CurrentOwnerPocketPairings

_SOCKET = "pocket-approval.sock"
_TIMEOUT = 1.0
_MAX_REPLY = 512
_OPERATIONS = {"status", "begin", "voice"}
_GRANT = re.compile(r"aps_[0-9a-f]{32}")


def _socket_path(workspace: Path) -> Path:
    if not hasattr(socketserver, "ThreadingUnixStreamServer") or not hasattr(os, "getuid"):
        raise OSError("Pocket approval requires local Unix sockets")
    root = workspace.resolve(strict=True)
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("Pocket approval requires the private owner workspace")
    return root / _SOCKET


def _check_socket(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("Invalid Pocket approval socket")


if hasattr(socketserver, "ThreadingUnixStreamServer"):
    class _ApprovalServer(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

        def __init__(self, path: str, handler: type[socketserver.StreamRequestHandler]) -> None:
            self._slots = BoundedSemaphore(8)
            super().__init__(path, handler)

        def process_request(self, request: socket.socket, client_address: str) -> None:
            if not self._slots.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._slots.release()
                raise

        def process_request_thread(self, request: socket.socket, client_address: str) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._slots.release()


class PocketApprovalServer:
    """One bounded Core-owned socket in the same private workspace as the voice witness."""

    def __init__(
        self, workspace: Path, dispatch: Callable[[str, UUID], dict[str, JsonValue]],
    ) -> None:
        path = _socket_path(workspace)
        try:
            _check_socket(path)
        except FileNotFoundError:
            pass
        else:
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(_TIMEOUT)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise OSError("Pocket approval socket is already open")

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.connection.settimeout(_TIMEOUT)
                try:
                    line = self.rfile.readline(64)
                    if not line.endswith(b"\n"):
                        return
                    operation, grant = line[:-1].decode("ascii").split(" ")
                    if operation not in _OPERATIONS or _GRANT.fullmatch(grant) is None:
                        return
                    payload: dict[str, JsonValue]
                    try:
                        result = dispatch(operation, UUID(hex=grant[4:]))
                        payload = {"result": result}
                    except PocketBrowserRejected as error:
                        payload = {"error": error.state}
                    raw = json.dumps(payload, ensure_ascii=True).encode("ascii") + b"\n"
                    if len(raw) <= _MAX_REPLY:
                        self.wfile.write(raw)
                except (OSError, ValueError):
                    return

        self._path = path
        self._server = _ApprovalServer(str(path), Handler)
        try:
            path.chmod(0o600)
        except OSError:
            self._server.server_close()
            path.unlink(missing_ok=True)
            raise
        self._thread = Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1},
                              name="eva-pocket-approval", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        self._path.unlink(missing_ok=True)


class PocketApprovalClient:
    """Wizard resolves the HTTPS cookie locally and forwards only the managed grant."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace
        self._records = CurrentOwnerPocketPairings(workspace)

    def _request(self, operation: str, grant: str) -> dict[str, JsonValue]:
        try:
            path = _socket_path(self._workspace)
            _check_socket(path)
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(_TIMEOUT)
                client.connect(str(path))
                client.sendall(f"{operation} {grant}\n".encode("ascii"))
                with client.makefile("rb") as stream:
                    line = stream.readline(_MAX_REPLY + 1)
            if len(line) > _MAX_REPLY or not line.endswith(b"\n"):
                raise ValueError("Invalid Pocket approval reply")
            payload = json.loads(line)
            if not isinstance(payload, dict):
                raise ValueError("Invalid Pocket approval reply")
            if payload.keys() == {"error"}:
                if payload["error"] == "re_pair":
                    raise PocketBrowserRejected("re_pair", 403)
                if payload["error"] == "conflict":
                    raise PocketBrowserRejected("conflict", 409)
            result = payload.get("result")
            if payload.keys() != {"result"} or not isinstance(result, dict):
                raise ValueError("Invalid Pocket approval reply")
            return result
        except (OSError, ValueError, RecursionError):
            raise PocketBrowserRejected("unavailable", 503) from None

    def _browser_request(self, operation: str, cookie: str | None) -> dict[str, JsonValue]:
        pairing = self._records.for_browser(cookie)
        if pairing is None:
            raise PocketBrowserRejected("re_pair", 403)
        payload = self._request(operation, pairing.grant_id)
        if self._records.for_browser(cookie) != pairing:
            raise PocketBrowserRejected("re_pair", 403)
        return payload

    def status(self, cookie: str | None) -> dict[str, JsonValue]:
        return self._browser_request("status", cookie)

    def begin(self, cookie: str | None) -> dict[str, JsonValue]:
        return self._browser_request("begin", cookie)

    def current_pairing_device(self, cookie: str) -> UUID | None:
        pairing = self._records.for_browser(cookie)
        return UUID(hex=pairing.grant_id[4:]) if pairing is not None else None

    def current_voice_device(self, cookie: str) -> UUID | None:
        device = self.current_pairing_device(cookie)
        if device is None:
            return None
        try:
            if self._request("voice", f"aps_{device.hex}") == {"approved": True} and self.current_pairing_device(cookie) == device:
                return device
        except PocketBrowserRejected:
            pass
        return None
