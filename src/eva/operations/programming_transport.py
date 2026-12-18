"""Bounded MCP stdio with a single, trusted Docker image. No host tools or credentials."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import tempfile
from typing import BinaryIO

_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
_ARCHIVE_LIMIT = 80 * 1024 * 1024
_LINE_LIMIT = 256 * 1024


class WorkspaceNotSaved(RuntimeError):
    """The live sandbox is still available for correcting a persistence failure."""


class Checkpoint:
    """A fresh container has no processes, even when its predecessor was interrupted."""

    def __init__(self, receipts):
        self.marker = receipts / "process-pending"
        self.interrupted = self.marker.exists()

    def before(self, name):
        if name == "start_process":
            # Make the uncertainty durable BEFORE sending a command over stdio.
            self.marker.mkdir(mode=0o700, exist_ok=True)
            self._sync()

    def _sync(self):
        directory = os.open(self.marker.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    async def verify(self, client):
        if self.interrupted:
            return {"idle": False, "reason": "interrupted_process", "semantic_success_verified": False}
        if not await client.processes_idle():
            return {"idle": False, "semantic_success_verified": False}
        try:
            await client.snapshot()
        except WorkspaceNotSaved:
            return {"idle": False, "reason": "workspace_not_saved", "semantic_success_verified": False}
        if self.marker.exists():
            self.marker.rmdir()
            self._sync()
        return {"idle": True, "semantic_success_verified": False}

    async def after(self, client, name, result):
        if name in ("list_directory", "read_file", "list_sessions"):
            return result
        if name == "start_process" and result.get("isError") is False:
            # Only a genuinely new launch can replace a lost attempt. Replaying a
            # receipt, checking status or reading files must never clear the marker.
            self.interrupted = False
        state = await self.verify(client)
        if state["idle"]:
            return result
        reason = state.get("reason", "process_pending")
        if reason == "process_pending":
            return {**result, "workspace_saved": False, "reason": reason}
        message = ("De vorige opdracht is onderbroken. Controleer het herstelde werk en start een nieuwe controle."
                   if self.interrupted else
                   "Opslag mislukt. De werkruimte is nog actief. Bewaar alleen gewone bestanden en mappen. "
                   "Zet symlinks, hardlinks, sockets en virtuele omgevingen (venv) in /tmp en controleer opnieuw.")
        return {**result, "workspace_saved": False, "reason": reason, "isError": True,
                "content": [*result.get("content", []), {"type": "text", "text": message}]}


@asynccontextmanager
async def _docker(*args, stdin: int | BinaryIO = asyncio.subprocess.DEVNULL):
    child = await asyncio.create_subprocess_exec(
        "docker", *args, stdin=stdin, env=_ENV, limit=_LINE_LIMIT,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        yield child
    finally:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
            # Drain any final pipe buffer before awaiting transport shutdown.
            assert child.stdout is not None
            while await child.stdout.read(65536):
                pass
            await child.wait()


class WorkspaceTransport:
    """The pinned server answers one request at a time. Never accept server requests."""

    def __init__(self, process, container, directory):
        self.process, self.container = process, container
        self.archive = Path(directory) / "workspace.tar"
        self.serial = 0

    async def request(self, method, params, *, notification=False):
        self.serial += 1
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            message["id"] = self.serial
        self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await self.process.stdin.drain()
        if notification:
            return {}
        response = json.loads(await self.process.stdout.readline())
        if (not isinstance(response, dict) or response.get("id") != self.serial
                or response.get("jsonrpc") != "2.0" or not isinstance(response.get("result"), dict)):
            raise RuntimeError("Unexpected programming response")
        return response["result"]

    async def initialize(self):
        await self.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "eva-programming", "version": "1"}})
        await self.request("notifications/initialized", {}, notification=True)
        if self.archive.exists():
            if self.archive.is_symlink() or self.archive.stat().st_size > _ARCHIVE_LIMIT:
                raise RuntimeError("Invalid archive")
            with self.archive.open("rb") as source:
                async with _docker("exec", "-i", self.container, "/usr/local/bin/python", "-ISB",
                                   "/opt/programming/snapshot.py", "restore", stdin=source) as proc:
                    if await proc.wait():
                        raise RuntimeError("Workspace restore failed")

    async def snapshot(self):
        # Archives are opaque bytes on the host. Extract ONLY in the next sandbox.
        with tempfile.NamedTemporaryFile(dir=self.archive.parent, delete=False) as target:
            try:
                async with _docker("exec", self.container, "/usr/local/bin/python", "-ISB",
                                   "/opt/programming/snapshot.py", "save") as proc:
                    assert proc.stdout is not None
                    while data := await proc.stdout.read(65536):
                        if target.tell() + len(data) > _ARCHIVE_LIMIT:
                            raise WorkspaceNotSaved("Workspace archive exceeded limit")
                        target.write(data)
                    if await proc.wait() or not target.tell():
                        raise WorkspaceNotSaved("Workspace save failed")
                target.flush()
                os.fsync(target.fileno())
                os.replace(target.name, self.archive)
                directory = os.open(self.archive.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                Path(target.name).unlink(missing_ok=True)

    async def list_tools(self):
        tools, params, seen = [], {}, set()
        while True:
            result = await self.request("tools/list", params)
            if not isinstance(result.get("tools"), list):
                raise RuntimeError("Incomplete programming catalog")
            tools.extend(result["tools"])
            cursor = result.get("nextCursor")
            if not cursor:
                return {"tools": tools}
            if not isinstance(cursor, str) or cursor in seen or len(seen) >= 3:
                raise RuntimeError("Invalid programming catalog cursor")
            seen.add(cursor)
            params = {"cursor": cursor}

    async def call_tool(self, name, arguments):
        result = await self.request("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result.get("content"), list) or type(result.get("isError")) is not bool:
            raise RuntimeError("Invalid programming tool result")
        return result

    async def processes_idle(self):
        result = await self.call_tool("list_sessions", {})
        if result["isError"] or result["content"] != [{"type": "text", "text": "No active sessions"}]:
            return False
        return await self._container_idle()

    async def _container_idle(self):
        # The registry alone cannot detect detached children. Check the actual
        # process count via Docker (init + MCP server only), never tool stdout.
        async with _docker("top", self.container, "-eo", "pid") as proc:
            assert proc.stdout is not None
            rows = (await proc.stdout.read()).splitlines()
            return not await proc.wait() and len(rows) == 3 and all(x.strip().isdigit() for x in rows[1:])


@asynccontextmanager
async def open_workspace(args, container, workspace, timeout):
    async with _docker(*args, stdin=asyncio.subprocess.PIPE) as process:
        client = WorkspaceTransport(process, container, workspace)
        async with asyncio.timeout(timeout):
            await client.initialize()
        yield client
