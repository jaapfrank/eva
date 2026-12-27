"""Authenticated loopback endpoint for Eva's existing ProgrammingWorkspaceClient."""
import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import threading
import time
from typing import cast

from eva.operations.programming_workspace import ProgrammingWorkspaceConfig, ProgrammingWorkspaces


def _object(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate key")
    return values


def _dispatch(manager, body):
    if not isinstance(body, dict):
        raise ValueError()
    session = body.get("session_key")
    keys = {"session_key", "action"}
    action = body.get("action")
    if set(body) == keys and action == "close":
        manager.close(session)
        return {"closed": True}
    workspace = body.get("workspace_key")
    if not isinstance(workspace, str):
        raise ValueError()
    keys.add("workspace_key")
    if set(body) == keys:
        if action == "list":
            return manager.list_tools(session, workspace_key=workspace)
        if action == "status":
            return manager.processes_idle(session, workspace_key=workspace)
    if action == "call" and set(body) == keys | {"name", "arguments", "request_id"}:
        return manager.call_tool(session, body["name"], body["arguments"], body["request_id"],
                                 workspace_key=workspace)
    raise ValueError()


class _Handler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *args):
        pass  # No request data or credentials in the journal.

    def _reply(self, status, body):
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        if len(raw) > 256 * 1024:
            status, raw = 502, b'{"error":"programming_response_limit"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        if self.path != "/programming":
            return self._reply(404, {"error": "not_found"})
        server = cast(ProgrammingServer, self.server)
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), server.authorization):
            return self._reply(401, {"error": "unauthorized"})
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get_all("Transfer-Encoding") or len(lengths) != 1
                    or not lengths[0].isascii() or not lengths[0].isdigit()
                    or not 1 <= int(lengths[0]) <= 1024 * 1024
                    or len(self.headers.get_all("Content-Type", [])) != 1
                    or self.headers.get_content_type() != "application/json"):
                raise ValueError()
            raw = self.rfile.read(int(lengths[0]))
            if len(raw) != int(lengths[0]):
                raise ValueError()
            result = _dispatch(server.manager, json.loads(raw, object_pairs_hook=_object))
        except (ValueError, TypeError, RecursionError, OverflowError):
            return self._reply(400, {"error": "invalid_programming_request"})
        except Exception:
            return self._reply(500, {"error": "programming_execution_unconfirmed"})
        self._reply(200, result)


class ProgrammingServer(ThreadingHTTPServer):
    def __init__(self, port, manager, token):
        if not 32 <= len(token) <= 256 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("Invalid programming service token")
        self.authorization = ("Bearer " + token).encode()
        self.manager = manager
        self.slots = threading.BoundedSemaphore(16)
        self.next_reap = time.monotonic() + 30
        super().__init__(("127.0.0.1", port), _Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def service_actions(self):
        if time.monotonic() >= self.next_reap:
            self.next_reap = time.monotonic() + 30
            self.manager.reap()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-dir", type=Path, default=Path("/etc/eva2/programming"))
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/eva-programming"))
    parser.add_argument("--port", type=int, default=8796)
    args = parser.parse_args()
    image = (args.config_dir / "image").read_text().strip()
    token = (args.config_dir / "token").read_text().strip()
    manager = ProgrammingWorkspaces(ProgrammingWorkspaceConfig(image, args.state_dir.resolve() / "workspaces"))
    try:
        with ProgrammingServer(args.port, manager, token) as server:
            signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
            server.serve_forever()
    finally:
        manager.close_all()


if __name__ == "__main__":
    main()
