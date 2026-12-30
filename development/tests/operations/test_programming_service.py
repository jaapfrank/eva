"""Focused boundaries between durable work and the shared host service."""
import asyncio
from datetime import UTC, datetime
from contextlib import contextmanager
import os
import secrets
from typing import cast
from eva.operations.programming_workspace import ProgrammingWorkspaceConfig, ProgrammingWorkspaces
import json
import threading
from types import SimpleNamespace
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from eva.operations.programming_service import ProgrammingServer
from eva.adapters.connectors.programming_workspace import ProgrammingWorkspaceClient
from eva.adapters.postgres import programming_actions as actions
from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope
from eva.application.conversation import ConversationActionCall, ConversationTurn


class Workspace:
    def __init__(self):
        self.calls = []
    def close(self, key):
        self.calls.append(("close", key))
    def processes_idle(self, key, *, workspace_key):
        self.calls.append(("status", key, workspace_key))
        return {"idle": False}
    def list_tools(self, key, *, workspace_key):
        self.calls.append(("list", key, workspace_key))
        return {"tools": []}
    def call_tool(self, key, name, arguments, request_id, *, workspace_key):
        self.calls.append((key, name, arguments, request_id, workspace_key))
        return {"content": [], "isError": False}


@pytest.fixture
def service():
    workspace = Workspace()
    server = ProgrammingServer(0, workspace, "x" * 40)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, workspace
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def request(server, data, token="x" * 40):
    url = "http://127.0.0.1:" + str(server.server_address[1]) + "/programming"
    req = Request(url, json.dumps(data).encode(), headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urlopen(req, timeout=3) as response:
        return json.load(response)


def test_stop_is_not_blocked_by_unrelated_work(service):
    server, workspace = service
    assert server.slots.acquire(blocking=False)
    try:
        assert request(server, {"action": "close", "session_key": "a" * 64}) == {"closed": True}
    finally:
        server.slots.release()
    assert workspace.calls == [("close", "a" * 64)]


def test_service_passes_bound_workspace_and_request_without_host_paths(service):
    server, workspace = service
    data = {"action": "call", "session_key": "a" * 64, "workspace_key": "b" * 64,
            "name": "read_file", "arguments": {"path": "/workspace/a.py"}, "request_id": "c" * 64}
    assert request(server, data)["isError"] is False
    assert workspace.calls[0] == ("a" * 64, "read_file", data["arguments"], "c" * 64, "b" * 64)
    with pytest.raises(HTTPError) as error:
        request(server, {**data, "host_path": "/home"})
    assert error.value.code == 400
    assert len(workspace.calls) == 1


def test_service_requires_existing_token_before_execution(service):
    server, workspace = service
    with pytest.raises(HTTPError) as error:
        request(server, {"action": "close", "session_key": "a" * 64}, token="wrong")
    assert error.value.code == 401
    assert workspace.calls == []


def test_client_stop_cancels_remote_session_after_http_cancel(monkeypatch):
    seen = []
    signal = CancellationSignal()
    async def post(self, payload):
        seen.append(payload)
        if payload["action"] != "close":
            signal.cancel()
            await asyncio.sleep(0)
        return {"closed": True}
    monkeypatch.setattr(ProgrammingWorkspaceClient, "_post", post)
    client = ProgrammingWorkspaceClient("http://localhost:1", "/unused")
    with cancellation_scope(signal), pytest.raises(WorkInterrupted):
        client.request("a" * 64, "b" * 64, "call", name="start_process")
    assert [x["action"] for x in seen] == ["call", "close"]


class Timeline:
    def __init__(self, *args):
        self.items = {}
    def events(self, name):
        return self.items.get(name, [])
    def create_thread(self, **kwargs):
        self.items[kwargs["thread_id"]] = [SimpleNamespace(payload={"data": kwargs["data"]})]


class Client:
    def __init__(self):
        self.calls = []
    def request(self, session, workspace, action, **kw):
        self.calls.append((session, workspace, action, kw))
        if action == "list":
            return {"tools": [{"name": "start_process", "description": "Run a process",
                               "inputSchema": {"type": "object", "properties": {"command": {"type": "string"}}}}]}
        return {"content": [{"type": "text", "text": "executed"}], "isError": False}
    def close(self, key):
        self.calls.append(("close", key))


def fixture_actions(monkeypatch, work_id="attempt-one"):
    monkeypatch.setattr(actions, "PostgresOperationalTimeline", Timeline)
    turn = ConversationTurn.private("tenant", "installation", "owner", "conversation", "message", "Write code", "2026-10-02T00:00:00Z")
    spec = SimpleNamespace(execution_id="stable-execution", work_id=work_id,
        source=SimpleNamespace(model_dump=lambda **kw: {"tenant": "tenant", "owner": "owner"}), source_ingress_sha256="a" * 64)
    client = Client()
    tool = actions.ProgrammingActions(None, spec, turn, lambda t: None, lambda t: None,
                                      lambda: datetime.now(UTC), client=client)
    return tool, turn, client


def test_resume_reuses_workspace_with_new_process_session(monkeypatch):
    first, _, _ = fixture_actions(monkeypatch)
    second, _, _ = fixture_actions(monkeypatch, "attempt-two")
    assert first.workspace_key == second.workspace_key
    assert first.session_key != second.session_key


def test_recorded_programming_step_replays_without_execution(monkeypatch):
    tool, turn, client = fixture_actions(monkeypatch)
    call = ConversationActionCall("call", actions.CALL, {"tool_name": "start_process", "arguments_json": '{"command":"python -V"}'})
    result = tool.execute(turn, call, step_index=2)
    assert tool.execute(turn, call, step_index=2) == result
    assert len(client.calls) == 1
    assert result.output["installed"] is False
    assert result.output["semantic_success_verified"] is False
    tool.close()
    assert client.calls[-1] == ("close", tool.session_key)


def test_catalog_listing_is_compact_and_specific_schema_is_available(monkeypatch):
    tool, turn, _ = fixture_actions(monkeypatch)
    compact = tool.execute(turn, ConversationActionCall("list", actions.LIST, {"tool_name": ""}))
    assert "inputSchema" not in cast(dict, compact.output["programming_result"])["tools"][0]
    detail = tool.execute(turn, ConversationActionCall("schema", actions.LIST, {"tool_name": "start_process"}), step_index=1)
    assert cast(dict, detail.output["programming_result"])["tools"][0]["inputSchema"]["type"] == "object"


def test_process_status_comes_from_bound_host_session(service):
    server, workspace = service
    assert request(server, {"action": "status", "session_key": "a" * 64,
                            "workspace_key": "b" * 64}) == {"idle": False}
    assert workspace.calls == [("status", "a" * 64, "b" * 64)]


def test_running_process_cannot_be_confirmed_by_tool_receipt(monkeypatch):
    tool, turn, client = fixture_actions(monkeypatch)
    tool.started = True
    assert tool.verify_idle() is False
    assert client.calls[-1][2] == "status"


def test_replay_only_attempt_still_inspects_and_closes_remote_session(monkeypatch):
    tool, turn, client = fixture_actions(monkeypatch)
    call = ConversationActionCall("launch", actions.CALL, {
        "tool_name": "start_process", "arguments_json": '{"command":"python -V"}'})
    saved = tool.execute(turn, call, step_index=2)
    tool.started = False  # New worker object over the same durable receipts.
    assert tool.pending(turn, step_index=2) == saved
    assert tool.started and tool.verify_idle() is False
    tool.close()
    assert [item[2] for item in client.calls if len(item) == 4] == ["call", "status"]
    assert client.calls[-1] == ("close", tool.session_key)


@pytest.mark.parametrize("invalid", ['{"command": "print("broken")"}', '[]', 'null'])
def test_invalid_arguments_are_correctable_before_admission(monkeypatch, invalid):
    from eva.application.conversation import ConversationActionInputRejected
    tool, turn, client = fixture_actions(monkeypatch)
    dispatches = []
    monkeypatch.setattr(tool, "dispatch", dispatches.append)
    bad = ConversationActionCall("bad", actions.CALL, {
        "tool_name": "start_process", "arguments_json": invalid})
    with pytest.raises(ConversationActionInputRejected) as error:
        tool.execute(turn, bad, step_index=3)
    assert error.value.fields == ("arguments_json",)
    assert error.value.prompt == actions._INVALID_ARGUMENTS
    assert not tool.started
    assert client.calls == dispatches == []
    assert tool.pending(turn, step_index=3) is None
    good = ConversationActionCall("corrected", actions.CALL, {
        "tool_name": "start_process", "arguments_json": '{"command":"python -V"}'})
    receipt = tool.execute(turn, good, step_index=3)
    assert receipt.output["status"] == "verified"
    assert len(client.calls) == len(dispatches) == 1
    assert tool.execute(turn, good, step_index=3) == receipt
    assert len(client.calls) == len(dispatches) == 1


@pytest.mark.parametrize("name,upstream,arguments", [
    (actions.WRITE, "write_file", {"path": "/workspace/quoted.py", "mode": "rewrite",
      "content": "message = \"Eva's café\"\npath = r'C:\\data'\nprint(message, path)\n"}),
    (actions.START, "start_process", {"command": "python /workspace/quoted.py", "timeout_ms": 1000}),
])
def test_typed_programming_arguments_reach_existing_mcp_once(monkeypatch, name, upstream, arguments):
    tool, turn, client = fixture_actions(monkeypatch)
    call = ConversationActionCall("typed", name, arguments)
    receipt = tool.execute(turn, call, step_index=4)
    assert client.calls[0][2] == "call"
    assert client.calls[0][3]["name"] == upstream
    assert client.calls[0][3]["arguments"] == arguments
    assert receipt.call == call  # Durable identity remains the original typed call.
    assert tool.pending(turn, step_index=4) == receipt
    assert tool.execute(turn, call, step_index=4) == receipt
    assert len(client.calls) == 1
    assert receipt.output["installed"] is False


def test_typed_programming_preserves_transport_uncertainty(monkeypatch):
    tool, turn, client = fixture_actions(monkeypatch)
    def uncertain(*args, **kwargs):
        raise RuntimeError("connection lost after possible dispatch")
    client.request = uncertain
    call = ConversationActionCall("typed", actions.START, {"command": "python -V", "timeout_ms": 0})
    with pytest.raises(RuntimeError, match="possible dispatch"):
        tool.execute(turn, call)
    assert tool.started and tool.pending(turn) is None
    tool.close()
    assert client.calls == [("close", tool.session_key)]


@contextmanager
def endpoint(tmp_path, manager):
    token = tmp_path / "token"
    token.write_text(secrets.token_hex(32))
    with ProgrammingServer(0, manager, token.read_text()) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield ProgrammingWorkspaceClient(f"http://127.0.0.1:{server.server_port}", str(token))
        finally:
            server.shutdown()
            thread.join()


def test_loopback_auth_and_strict_shape(tmp_path):
    with endpoint(tmp_path, None) as client:
        for path, token, body, status in (
            ("/programming", "wrong", b"{}", 401),
            ("/other", client._token(), b"{}", 404),
            ("/programming", client._token(), b'{"action":"list","action":"close"}', 400),
            ("/programming", client._token(), b'{"action":"list","host_path":"/tmp"}', 400),
        ):
            request = Request(client.url + path, data=body, headers={
                "Content-Type": "application/json", "Authorization": "Bearer " + token})
            with pytest.raises(HTTPError) as failure:
                urlopen(request, timeout=3)
            assert failure.value.code == status


@pytest.mark.skipif(not os.environ.get("EVA_TEST_PROGRAMMING_IMAGE"), reason="requires the isolated task image")
def test_image_programming_lifecycle(tmp_path):
    import subprocess

    image = os.environ["EVA_TEST_PROGRAMMING_IMAGE"]
    config = ProgrammingWorkspaceConfig(image, tmp_path / "workspaces")
    session, workspace = secrets.token_hex(32), secrets.token_hex(32)
    manager = ProgrammingWorkspaces(config)
    try:
        with endpoint(tmp_path, manager) as client:
            def call(name, request_id=None, **arguments):
                result = client.request(session, workspace, "call", name=name, arguments=arguments,
                                        request_id=request_id or secrets.token_hex(32))
                assert result["isError"] is False, result
                return result["content"][0]["text"]

            listing = client.request(session, workspace, "list")
            assert {"start_process", "write_file", "read_file"} <= {tool["name"] for tool in listing["tools"]}
            name = "eva-programming-" + config.namespace + "-" + session
            inspect = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]
            options = inspect["HostConfig"]
            assert options["NetworkMode"] == "none" and options["ReadonlyRootfs"]
            assert options["CapDrop"] == ["ALL"] and options["PidsLimit"] == config.pids
            assert not options["Binds"] and all(m["Type"] == "tmpfs" for m in inspect["Mounts"])
            assert options["Memory"] == config.memory_mb * 1024**2
            assert inspect["Config"]["User"] == "10001:10001"
            assert "no-new-privileges" in options["SecurityOpt"]
            assert str(tmp_path) not in json.dumps(inspect["Config"]["Env"])
            code = "from pathlib import Path\nPath('done.txt').write_text('pass')\n"
            receipt = secrets.token_hex(32)
            for _ in range(2):
                call("write_file", receipt, path="/workspace/test.py", content=code, mode="append")
            assert call("read_file", path="test.py") == code
            assert call("start_process", command="python test.py", timeout_ms=10000).startswith("Exit code 0")
            assert call("read_file", path="done.txt") == "pass"
            call("write_file", path="dashboard.test.js", content=(
                "const test=require('node:test');const assert=require('node:assert/strict');"
                "test('synthetic dashboard',()=>assert.equal(['Today','Week'].length,2))"))
            run = call("start_process", command="node --test dashboard.test.js", timeout_ms=5000)
            assert run.startswith("Exit code 0") and "synthetic dashboard" in run
            call("write_file", path="Cargo.toml", content=(
                '[package]\nname="probe"\nversion="0.1.0"\nedition="2021"\n[lib]\npath="probe.rs"\n'))
            call("write_file", path="probe.rs", content="#[test] fn task_probe() { assert_eq!(2 + 3, 5); }")
            rust = call("start_process", command=(
                'test "$CARGO_NET_OFFLINE" = true && cargo test --offline --lib && test ! -e target'),
                timeout_ms=20000)
            assert rust.startswith("Exit code 0") and "task_probe ... ok" in rust, rust
            isolation = call("start_process", command=(
                "set -eu; test ! -e /var/run/docker.sock; test ! -e /etc/eva2; "
                "test $(id -u) = 10001; test ! -w /opt/programming; git --version; "
                "python -c 'import socket;assert socket.if_nameindex()==[(1,\"lo\")]'"))
            assert isolation.startswith("Exit code 0"), isolation
            reply = call("start_process", command="sleep 1; echo finished", timeout_ms=0)
            pid = int(reply.split()[2].rstrip("."))
            assert client.request(session, workspace, "status")["idle"] is False
            assert "finished" in call("read_process_output", pid=pid, timeout_ms=5000)
            assert client.request(session, workspace, "status")["idle"] is True
            assert client.close(session) == {"closed": True}
            session = secrets.token_hex(32)
            assert call("read_file", path="done.txt") == "pass"
            assert client.close(session) == {"closed": True}
            session, workspace = secrets.token_hex(32), secrets.token_hex(32)
            assert "done.txt" not in call("list_directory")
            assert client.close(session) == {"closed": True}
    finally:
        manager.close_all()
    assert not subprocess.check_output(["docker", "ps", "-aq", "--filter", f"label=eva.programming={config.namespace}"])


@pytest.mark.skipif(not os.environ.get("EVA_TEST_PROGRAMMING_IMAGE"), reason="requires the isolated task image")
def test_no_snapshot_mid_process_or_false_idle_after_restart(tmp_path):
    image = os.environ["EVA_TEST_PROGRAMMING_IMAGE"]
    config = ProgrammingWorkspaceConfig(image, tmp_path / "workspaces")
    workspace, attempt = secrets.token_hex(32), secrets.token_hex(32)
    pending_id = secrets.token_hex(32)
    delayed = {"command": "printf pending > changing; sleep 40", "timeout_ms": 0}
    archive = config.workspace_root / workspace / "workspace.tar"
    manager = ProgrammingWorkspaces(config)
    try:
        manager.call_tool(attempt, "write_file", {"path": "stable", "content": "ok"},
                          secrets.token_hex(32), workspace_key=workspace)
        initial = archive.stat().st_mtime_ns
        pending = manager.call_tool(attempt, "start_process", delayed, pending_id, workspace_key=workspace)
        assert not pending["workspace_saved"] and pending["reason"] == "process_pending"
        manager.call_tool(attempt, "write_file", {"path": "more", "content": "transient"},
                          secrets.token_hex(32), workspace_key=workspace)
        assert not manager.processes_idle(attempt, workspace_key=workspace)["idle"]
        assert archive.stat().st_mtime_ns == initial
    finally:
        manager.close_all()
    manager = ProgrammingWorkspaces(config)
    try:
        next_attempt = secrets.token_hex(32)
        assert manager.call_tool(next_attempt, "start_process", delayed, pending_id, workspace_key=workspace) == pending
        status = manager.processes_idle(next_attempt, workspace_key=workspace)
        assert not status["idle"] and status["reason"] == "interrupted_process"
        check = manager.call_tool(next_attempt, "start_process",
            {"command": "test -f stable && test ! -e changing && test ! -e more"},
            secrets.token_hex(32), workspace_key=workspace)
        assert "Exit code 0" in check["content"][0]["text"] and not check["isError"]
        assert manager.processes_idle(next_attempt, workspace_key=workspace)["idle"]
        issue = manager.call_tool(next_attempt, "start_process", {"command": "ln -s /tmp .venv-test"},
                                  secrets.token_hex(32), workspace_key=workspace)
        assert issue["isError"] and issue["reason"] == "workspace_not_saved"
        assert "/tmp" in issue["content"][-1]["text"]
        assert not manager.processes_idle(next_attempt, workspace_key=workspace)["idle"]
        correction = manager.call_tool(next_attempt, "start_process", {"command": "unlink .venv-test"},
                                       secrets.token_hex(32), workspace_key=workspace)
        assert not correction["isError"]
        assert manager.processes_idle(next_attempt, workspace_key=workspace)["idle"]
    finally:
        manager.close_all()


def test_pending_programming_replay_checks_authority_and_keeps_cleanup(monkeypatch):
    from eva.application.conversation import ConversationConflict

    old, turn, _ = fixture_actions(monkeypatch)
    call = ConversationActionCall("saved", actions.LIST, {"tool_name": ""})
    receipt = old.execute(turn, call, step_index=4)
    current, _, client = fixture_actions(monkeypatch)
    current.timeline = old.timeline

    def denied(_):
        raise ConversationConflict("revoked")

    monkeypatch.setattr(current, "authorize", denied)
    with pytest.raises(ConversationConflict, match="revoked"):
        current.pending(turn, step_index=4)
    assert not current.started
    monkeypatch.setattr(current, "authorize", lambda _: None)
    assert current.pending(turn, step_index=4) == receipt
    assert current.started
    changed = ConversationActionCall("other", actions.LIST, {"tool_name": ""})
    with pytest.raises(ConversationConflict, match="programming replay differs"):
        current.execute(turn, changed, step_index=4)
    current.close()
    assert client.calls == [("close", current.session_key)]
