"""Host-only transfer of one active Pocket voice turn to Core."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import secrets
import socket
import socketserver
from socketserver import StreamRequestHandler
import stat
import os
from threading import RLock, Thread
from time import monotonic
from typing import Literal
from uuid import UUID

from eva.operations.appliance_realtime_voice import CodexVoiceCall


_TICKET = re.compile(r"[A-Za-z0-9_-]{43}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SOCKET = "pocket-voice.sock"
_TIMEOUT = 1.0
_MAX_ACTIVE = 32


@dataclass
class _Turn:
    call: CodexVoiceCall
    browser_cookie: str
    device: UUID
    digest: str
    deadline: float
    claimed: bool = False


class PocketVoiceHandoff:
    """Pairings and one-use tickets stay in the Wizard's process."""

    def __init__(
        self, workspace: Path, verify_browser: Callable[[str], UUID | None], *,
        current_pairing: Callable[[str], UUID | None] | None = None,
    ) -> None:
        factory = getattr(socketserver, "ThreadingUnixStreamServer", None)
        if factory is None:
            raise OSError("Pocket voice requires local Unix sockets")
        root = workspace.resolve(strict=True)
        info = root.stat()
        if not root.is_dir() or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise OSError("Pocket voice requires a private workspace")
        self._lock = RLock()
        self._devices: dict[str, tuple[str, UUID, float]] = {}
        self._turns: dict[str, _Turn] = {}
        self._verify_browser = verify_browser
        # Core checks approval at admission and before each effect. Its witness
        # lookup must not call Core back; Wizard attests only its current pairing.
        self._current_pairing = current_pairing or verify_browser
        self._path = root / _SOCKET
        self._recover_socket_path()

        owner = self
        class Handler(StreamRequestHandler):
            def handle(self) -> None:
                self.connection.settimeout(_TIMEOUT)
                try:
                    line = self.rfile.readline(128).decode("ascii").strip()
                    op, ticket, digest = line.split()
                    if op not in {"claim", "check"}:
                        return
                    device = owner._validate(op == "claim", ticket, digest)
                    if device is not None:
                        self.wfile.write(device.hex.encode("ascii") + b"\n")
                except (OSError, ValueError, RuntimeError):
                    return

        self._server = factory(str(self._path), Handler)
        self._server.daemon_threads = True
        self._path.chmod(0o600)
        self._thread = Thread(target=self._server.serve_forever, name="eva-pocket-voice", daemon=True)
        self._thread.start()

    def _recover_socket_path(self) -> None:
        try:
            info = self._path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode):
            raise OSError("Invalid Pocket voice socket")
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(_TIMEOUT)
            try:
                probe.connect(str(self._path))
            except ConnectionRefusedError:
                self._path.unlink()
                return
        raise OSError("Pocket voice socket is already open")

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._path.unlink(missing_ok=True)

    def bind(self, session_id: str, browser_cookie: str) -> bool:
        device = self._verify_browser(browser_cookie)
        if device is None or not session_id:
            return False
        with self._lock:
            now = monotonic()
            self._devices = {k: v for k, v in self._devices.items() if v[2] > now}
            if session_id in self._devices or len(self._devices) < _MAX_ACTIVE:
                self.revoke(session_id)
                self._devices[session_id] = (browser_cookie, device, now + 1800)
                return True
            return False

    def revoke(self, session_id: str) -> None:
        with self._lock:
            self._devices.pop(session_id, None)
            self._turns = {k: v for k, v in self._turns.items() if v.call.session_id != session_id}

    @contextmanager
    def issue(self, call: CodexVoiceCall, text: str) -> Iterator[str | None]:
        with self._lock:
            binding = self._devices.get(call.session_id)
            if binding is None:
                ticket = None
            else:
                cookie, device, deadline = binding
                call.check_live()
                if deadline <= monotonic() or self._current_pairing(cookie) != device:
                    raise ValueError("Pocket voice approval is no longer current")
                self._turns = {k: v for k, v in self._turns.items() if v.deadline > monotonic()}
                if len(self._turns) >= _MAX_ACTIVE:
                    raise ValueError("Pocket voice is busy")
                ticket = secrets.token_urlsafe(32)
                self._turns[ticket] = _Turn(
                    call, cookie, device, sha256(text.encode("utf-8")).hexdigest(), monotonic() + 120,
                )
        try:
            yield ticket
            if ticket is not None:
                self._require_current_reply(ticket)
        finally:
            if ticket is not None:
                with self._lock:
                    self._turns.pop(ticket, None)

    def _require_current_reply(self, ticket: str) -> None:
        # Core has returned. Recheck approval outside the witness lock, then
        # check the original claimed turn again in case the session changed.
        with self._lock:
            turn = self._turns.get(ticket)
        if (turn is None or self._verify_browser(turn.browser_cookie) != turn.device
                or self._validate(False, ticket, turn.digest) != turn.device):
            raise ValueError("Pocket voice reply is no longer current")

    def _validate(self, claim: bool, ticket: str, digest: str) -> UUID | None:
        if not _TICKET.fullmatch(ticket) or not _DIGEST.fullmatch(digest):
            return None
        with self._lock:
            turn = self._turns.get(ticket)
            binding = None if turn is None else self._devices.get(turn.call.session_id)
            if (turn is None or turn.deadline <= monotonic() or turn.digest != digest
                    or claim == turn.claimed or binding is None
                    or binding[:2] != (turn.browser_cookie, turn.device) or binding[2] <= monotonic()):
                return None
            turn.call.check_live()
            if self._current_pairing(turn.browser_cookie) != turn.device:
                return None
            turn.call.check_live()
            if claim:
                turn.claimed = True
            return turn.device


def confirm_pocket_voice_witness(
    workspace: Path, *, ticket: str, digest: str, operation: Literal["claim", "check"],
) -> UUID:
    """Core consults the live Wizard at admission and before each effect."""
    if not _TICKET.fullmatch(ticket) or not _DIGEST.fullmatch(digest):
        raise ValueError("Invalid Pocket voice turn")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(_TIMEOUT)
        client.connect(str(workspace / _SOCKET))
        client.sendall(f"{operation} {ticket} {digest}\n".encode("ascii"))
        with client.makefile("rb") as stream:
            reply = stream.readline(35).decode("ascii").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", reply):
        raise ValueError("Pocket voice turn is not current")
    return UUID(hex=reply)
