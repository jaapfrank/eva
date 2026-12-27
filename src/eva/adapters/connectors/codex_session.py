"""Local Windows Codex app-server client. No client-supplied executable, thread lookup by name or shell input."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import json
import os
from pathlib import PureWindowsPath
import queue
import re
import subprocess
import threading
import time
from uuid import NAMESPACE_URL, uuid5


class HandoffError(RuntimeError):
    """Fixed diagnostic only. RPC responses may contain private history."""


class WriterBusy(HandoffError):
    pass


def _executable():
    # Resolve the current packaged binary after Store updates, even without an interactive WSL PATH.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "WSL_INTEROP") if k in os.environ}
    windows = "/mnt/c/Windows"
    result = subprocess.run([windows + "/System32/WindowsPowerShell/v1.0/powershell.exe",
        "-NoProfile", "-NonInteractive", "-Command", r"Join-Path (Get-AppxPackage -Name OpenAI.Codex).InstallLocation 'app\resources\codex.exe'"],
        env=env, cwd=windows, stdin=subprocess.DEVNULL, capture_output=True, timeout=12, check=True)
    name = result.stdout.decode("ascii").strip().replace("\\", "/")
    if not re.fullmatch(r"C:/Program Files/WindowsApps/OpenAI\.Codex_[\d.]+_(?:x64|arm64)__[a-z0-9]+"
                        r"/app/resources/codex\.exe", name, re.I):
        raise HandoffError("unexpected host executable")
    return "/mnt/c" + name[2:]


def _launch():
    env = {k: os.environ[k] for k in ("HOME", "PATH", "WSL_INTEROP") if k in os.environ}
    return subprocess.Popen([_executable(), "app-server", "--stdio"], cwd="/mnt/c/Windows", env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


class Client:
    def __init__(self, process):
        self.process = process
        self.responses = queue.Queue(maxsize=16)
        self.sequence = 0
        self.refused = False
        self.write_lock = threading.Lock()
        threading.Thread(target=self._receive, daemon=True).start()

    def send(self, **payload):
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
        with self.write_lock:
            self.process.stdin.write(encoded)
            self.process.stdin.flush()

    def _receive(self):
        try:
            while True:
                line = self.process.stdout.readline(8 * 1024 * 1024)
                if not line.endswith(b"\n"):
                    break
                msg = json.loads(line)
                if "id" not in msg:
                    continue
                if "method" in msg:
                    # No elevation, user impersonation or dynamic tools from an unattended client.
                    self.refused = True
                    self.send(id=msg["id"], error={"code": -32601, "message": "Interactive client required"})
                else:
                    self.responses.put_nowait(msg)
        except (ValueError, OSError, queue.Full):
            pass
        finally:
            with suppress(queue.Full):
                self.responses.put_nowait(None)

    def call(self, method, **params):
        self.sequence += 1
        self.send(id=self.sequence, method=method, params=params)
        try:
            msg = self.responses.get(timeout=15)
        except queue.Empty:
            raise HandoffError("Codex response timed out") from None
        if not msg or msg.get("id") != self.sequence:
            raise HandoffError("lost Codex response")
        if "error" in msg:
            error = msg["error"]
            if (method == "thread/resume" and error.get("code") == -32600
                    and "already has an active writer" in error.get("message", "")):
                raise WriterBusy("session open in another client")
            raise HandoffError("Codex rejected " + method)
        if not isinstance(msg.get("result"), dict):
            raise HandoffError("missing Codex response")
        return msg["result"]


@contextmanager
def local_client():
    with _launch() as process:
        client = Client(process)
        try:
            client.call("initialize", clientInfo={"name": "eva_local", "version": "1.0.0"},
                        capabilities={"experimentalApi": True, "requestAttestation": False})
            client.send(method="initialized")
            yield client
        finally:
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def _verify(row, binding):
    if (row.get("id") != binding.thread_id or row.get("ephemeral") is not False
            or row.get("parentThreadId") or row.get("attachedToThreadId")
            or PureWindowsPath(row.get("cwd", "")) != PureWindowsPath(binding.cwd)):
        raise HandoffError("Codex project identity differs")


def verify_binding(client, binding):
    """Metadata only. Never resume to find out whether a session exists."""
    rows = client.call("thread/list", includedThreadIds=[binding.thread_id], archived=False,
                       currentAccountOnly=True, useStateDbOnly=True, includeAttachedThreads=False,
                       cwd=binding.cwd, limit=2, sourceKinds=["appServer", "vscode", "cli", "exec", "unknown"])["data"]
    if len(rows) != 1:
        raise HandoffError("expected one unarchived local project thread")
    _verify(rows[0], binding)


def _own_turn(client, thread, identifier):
    history = client.call("thread/turns/list", threadId=thread, itemsView="summary",
                          sortDirection="desc", limit=3, deferImages=True)
    matches = [turn for turn in history["data"] if any(item.get("type") == "userMessage"
               and item.get("clientId") == identifier for item in turn.get("items", ()))]
    if len(matches) > 1:
        raise HandoffError("duplicate Codex submission")
    return matches[0] if matches else None


def _result(turn):
    if turn["status"] != "completed" or turn.get("error"):
        raise HandoffError("Codex turn did not complete")
    messages = [i["text"] for i in turn["items"] if i.get("type") == "agentMessage"
                and i.get("phase") in (None, "final_answer") and i.get("text", "").strip()]
    if not messages:
        raise HandoffError("missing final response")
    return messages[-1][:12000]


def continue_session(client, binding, instruction, execution_id, check, dispatch, *, delay=1.5):
    """One existing chat, one durable claim, at most one queue/add. Never steer a running turn."""
    thread = binding.thread_id
    identifier = str(uuid5(NAMESPACE_URL, "eva/codex/" + execution_id))
    check()
    verify_binding(client, binding)
    if _own_turn(client, thread, identifier) or client.call("thread/queue/list", threadId=thread, limit=1)["data"]:
        raise HandoffError("existing or pending submission")
    check()
    try:
        # Resume can itself consume pending work, so it must follow authorization and an empty queue.
        resumed = client.call("thread/resume", threadId=thread, excludeTurns=True)
        _verify(resumed["thread"], binding)
        local = True
    except WriterBusy:
        local = False  # Desktop owns this session and consumes its own queue.
    check()
    if client.refused or client.call("thread/queue/list", threadId=thread, limit=1)["data"]:
        raise HandoffError("session unavailable")
    verify_binding(client, binding)
    prompt = ("Via Eva. Werk uitsluitend verder in dit bestaande project. Respecteer de lopende "
              "werkafspraken en de wijzigingen van de gebruiker. Controleer je resultaat. "
              "Neem geen andere sessies over. Rapporteer wat gelukt is en wat nog openstaat.\n\n"
              "Als er andere projecten genoemd zijn, werk alleen aan het deel voor dit gesprek.\n"
              "Opdracht van de eigenaar voor dit project\n" + instruction)
    if _own_turn(client, thread, identifier) or client.refused:
        raise HandoffError("already submitted or interactive approval required")
    dispatch()
    submission = client.call("thread/queue/add", threadId=thread, clientUserMessageId=identifier,
                             input=[{"type": "text", "text": prompt, "text_elements": []}])["queuedSubmission"]
    if submission["clientUserMessageId"] != identifier or not submission["id"]:
        raise HandoffError("Codex receipt differs")
    turn = None
    try:
        while True:
            check()
            if client.refused:
                raise HandoffError("interactive action required")
            turn = _own_turn(client, thread, identifier)
            # Other writers can transiently expose interrupted with a null completion time.
            if turn and turn.get("completedAt") is not None:
                check()
                return _result(turn)
            time.sleep(delay)
    except BaseException:
        with suppress(Exception):
            if turn is None:
                client.call("thread/queue/delete", threadId=thread, queuedSubmissionId=submission["id"])
            elif local and turn.get("completedAt") is None:
                client.call("turn/interrupt", threadId=thread, turnId=turn["id"])
        raise
