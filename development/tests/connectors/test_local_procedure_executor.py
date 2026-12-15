"""Exercise the actual executor's bindings and limits without starting Docker."""
from __future__ import annotations

import hashlib
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from eva.adapters.connectors import procedure_execution as client
from eva.adapters.postgres.tool_program_actions import program_descriptors
from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope
from eva.bootstrap.delegated_digital_composition import _configuration_value
from eva.contracts.canonical_json import canonical_sha256
from eva.operations import procedure_execution as sandbox


CONFIG = {"transport": "local_docker", "image_id": "sha256:" + "1"*64,
          "timeout_seconds": 20, "output_bytes": 16384}


@pytest.fixture
def config(monkeypatch, tmp_path):
    path = tmp_path / "executor.json"
    path.write_text(json.dumps(CONFIG))
    monkeypatch.setenv("EVA_PROCEDURE_EXECUTION_CLIENT_FILE", str(path))
    monkeypatch.setattr(sandbox.subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected process"))
    monkeypatch.setattr(client, "build_opener", lambda *a: pytest.fail("unexpected HTTP transport"))
    return path


def local():
    adapter = client.configured_procedure_executor()
    assert isinstance(adapter, client.LocalProcedureExecutionClient)
    return adapter


def configuration_digest(value: object) -> str:
    assert isinstance(value, dict)
    return canonical_sha256(value)


def test_transport_enters_shared_profile_without_credentials_or_runtime_objects(config):
    value = _configuration_value(local())
    assert value == CONFIG
    assert configuration_digest(value) == canonical_sha256(CONFIG)
    descriptors = program_descriptors()
    assert len(descriptors) == 1
    descriptor = descriptors[0]
    assert descriptor.name == "run_tool_program"
    assert "16384" in descriptor.description
    config.write_text(json.dumps(dict(CONFIG, image_id="sha256:" + "2"*64)))
    assert configuration_digest(_configuration_value(local())) != configuration_digest(value)


@pytest.mark.parametrize("change", [
    {"url": "https://other.invalid"}, {"token_file": "/unused"}, {"command": "python"},
    {"transport": "local"}, {"image_id": "python:3"}, {"image_id": "sha256:" + "a"*63},
    {"image_id": None}, {"timeout_seconds": 20.0}, {"timeout_seconds": 0},
    {"output_bytes": True}, {"output_bytes": 16385}, {"timeout_seconds": 21},
])
def test_local_config_is_closed(config, change):
    config.write_text(json.dumps(CONFIG | change))
    with pytest.raises(ValueError):
        client.configured_procedure_executor()


@pytest.mark.parametrize("field", tuple(CONFIG))
def test_no_defaults_for_partial_local_config(config, field):
    config.write_text(json.dumps({key: value for key, value in CONFIG.items() if key != field}))
    with pytest.raises(ValueError):
        client.configured_procedure_executor()


def test_existing_executor_owns_isolation_cleanup_and_result_contract(config, monkeypatch):
    commands = []
    code = "print('café')"
    data = {"z": [1, 2.5], "a": "café"}

    def capture(argv, payload, *, deadline, limit, cancel_event):
        commands.append(argv)
        assert not cancel_event.is_set() and (deadline, limit) == (20, 16384)
        assert payload == client.encoded_input(data)
        assert argv[:3] == ["docker", "run", "--rm"] and argv[-4] == CONFIG["image_id"]
        for flag, value in (("--network", "none"), ("--pull", "never"), ("--cap-drop", "ALL"),
                            ("--user", "65534:65534"), ("--security-opt", "no-new-privileges")):
            assert argv[argv.index(flag)+1] == value
        assert "--read-only" in argv and argv.count("--mount") == 1
        mount = argv[argv.index("--mount")+1]
        assert mount.endswith(",dst=/eva-procedure.py,readonly")
        assert Path(mount.split("src=")[1].split(",")[0]).read_text() == code
        return {"exit_code": 0, "stdout": "café", "stderr": "", "timed_out": False,
                "cancelled": False, "stdout_truncated": False, "stderr_truncated": False}

    def cleanup(argv, **kwargs):
        commands.append(argv)
        return {"exit_code": 0, "timed_out": False}

    monkeypatch.setattr(sandbox, "_capture_input", capture)
    monkeypatch.setattr(sandbox, "_capture", cleanup)
    report = local().execute(code, data)
    assert len(commands) == 2 and commands[1] == ["docker", "rm", "--force",
                                                 commands[0][commands[0].index("--name")+1]]
    assert report["contract"] == "EvaIsolatedProcedureExecution/v1"
    assert report["source_sha256"] == hashlib.sha256(code.encode()).hexdigest()
    assert report["input_sha256"] == hashlib.sha256(client.encoded_input(data)).hexdigest()
    assert report["semantic_success_verified"] is report["installed"] is False


@pytest.mark.parametrize("field", ["contract", "image_id", "source_sha256", "input_sha256"])
def test_mismatched_execution_proof_fails_closed(config, monkeypatch, field):
    report = {"contract": "EvaIsolatedProcedureExecution/v1", "image_id": CONFIG["image_id"],
              "source_sha256": hashlib.sha256(b"pass").hexdigest(),
              "input_sha256": hashlib.sha256(b"{}").hexdigest()}
    report[field] = "changed"
    monkeypatch.setattr(sandbox.ProcedureExecutor, "execute", lambda *a, **kw: report)
    with pytest.raises(ValueError, match="binding differs"):
        local().execute("pass", {})


def test_cancellation_reaches_polling_loop_and_rejects_late_result(config, monkeypatch):
    signal = CancellationSignal()
    calls = []

    def interrupted(*a, cancel_event, **kw):
        assert not cancel_event.is_set()
        calls.append("started")
        signal.cancel()
        assert cancel_event.is_set()
        return {"cancelled": True}

    def cleanup(*a, **kw):
        calls.append("cleaned")
        return {"exit_code": 0, "timed_out": False}

    monkeypatch.setattr(sandbox, "_capture_input", interrupted)
    monkeypatch.setattr(sandbox, "_capture", cleanup)
    with cancellation_scope(signal):
        with pytest.raises(WorkInterrupted):
            local().execute("pass", {})
        with pytest.raises(WorkInterrupted):
            local().execute("pass", {})
    assert calls == ["started", "cleaned"]


@pytest.mark.parametrize(("source", "data"), [
    ("", {}), ("é"*8193, {}), ("pass", {"value": "a"*32768}), ("pass", {"x": float("nan")}),
])
def test_no_process_for_invalid_or_oversized_input(config, source, data):
    with pytest.raises(ValueError):
        local().execute(source, data)


def test_http_transport_still_uses_the_pinned_endpoint_and_binding(config, monkeypatch):
    token = config.parent / "token"
    token.write_text("x"*32)
    config.write_text(json.dumps({"url": "https://example.invalid", "token_file": str(token),
        "image_id": CONFIG["image_id"], "timeout_seconds": 60}))
    adapter = client.configured_procedure_executor()
    assert isinstance(adapter, client.ProcedureExecutionClient)

    def send(request, timeout):
        assert request.full_url == "https://example.invalid/run-procedure" and timeout == 60
        assert json.loads(request.data) == {"source": "pass", "input_data": {}}
        return BytesIO(json.dumps({"contract": "EvaIsolatedProcedureExecution/v1",
            "image_id": CONFIG["image_id"], "source_sha256": hashlib.sha256(b"pass").hexdigest(),
            "input_sha256": hashlib.sha256(b"{}").hexdigest()}).encode())

    monkeypatch.setattr(client, "build_opener", lambda *a: SimpleNamespace(open=send))
    assert adapter.execute("pass", {})["image_id"] == CONFIG["image_id"]
