import json

import httpx2 as httpx

from eva.adapters.connectors.programming_workspace import ProgrammingWorkspaceClient
from tools.check_programming_workspace import diagnose


def test_absent_invalid_and_unreachable_are_distinct(tmp_path, monkeypatch):
    key = "EVA_PROGRAMMING_WORKSPACE_CLIENT_FILE"
    monkeypatch.delenv(key, raising=False)
    assert diagnose()["configuration"] == "absent"
    cfg = tmp_path / "client.json"
    monkeypatch.setenv(key, str(cfg))
    assert diagnose()["configuration"] == "invalid"
    cfg.write_text(json.dumps(dict(url="http://localhost", token_file=str(tmp_path / "token"),
                                   timeout_seconds=30)))

    def offline(*args):
        raise httpx.ConnectError("private endpoint")

    monkeypatch.setattr(ProgrammingWorkspaceClient, "request", offline)
    monkeypatch.setattr(ProgrammingWorkspaceClient, "close", offline)
    result = diagnose()
    assert result["service"] == "unreachable"
    assert len(result["model_tools"]) == 4
    assert not result["closed"] and "private" not in repr(result)


def test_diagnostics_close_probe_and_hide_external_tool_names(tmp_path, monkeypatch):
    cfg = tmp_path / "client.json"
    cfg.write_text(json.dumps(dict(url="http://localhost", token_file=str(tmp_path / "token"),
                                   timeout_seconds=30)))
    monkeypatch.setenv("EVA_PROGRAMMING_WORKSPACE_CLIENT_FILE", str(cfg))
    attempts = []

    def unexpected(client, attempt, workspace, action):
        assert action == "list" and attempt != workspace
        attempts.append(attempt)
        return {"tools": [{"name": "unknown_private_tool"}]}

    def close(client, attempt):
        assert attempts.pop() == attempt
        return {"closed": True}

    monkeypatch.setattr(ProgrammingWorkspaceClient, "request", unexpected)
    monkeypatch.setattr(ProgrammingWorkspaceClient, "close", close)
    result = diagnose()
    assert result["closed"] and not attempts
    assert result["service"] == "unexpected_tools"
    assert "private" not in repr(result)
