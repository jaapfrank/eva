"""The native Wizard checks real local HTTP without duplicating Core's work store."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import socket
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import uvicorn

from eva.adapters.api.appliance_maintenance_status import install_appliance_maintenance_status
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.operations.appliance_maintenance_status import core_maintenance_active
from eva.operations.appliance_setup import ApplianceSetupService


PATH = "/internal/v1/maintenance/work-active"
TOKEN = "fixture-local-maintenance-" + "x" * 50


def test_spoken_timeout_logs_only_the_failure_and_never_retries(tmp_path, monkeypatch, capsys):
    from unittest.mock import Mock
    from eva.operations import appliance_maintenance_status as status

    token = tmp_path / "token"
    token.write_text(TOKEN)
    conn = Mock()
    conn.getresponse.side_effect = TimeoutError("sensitive content")
    monkeypatch.setattr(status, "HTTPConnection", Mock(return_value=conn))
    result = status.local_work_read("http://127.0.0.1", token, "POST", "/internal/v1/dashboard/work/spoken",
                                    payload={"text": "private question"}, limit=32768)
    assert result is None
    conn.request.assert_called_once()
    conn.close.assert_called_once()
    assert capsys.readouterr().out.strip() == "eva_spoken_work status=timeout"


def _headers(path=PATH):
    proof = hmac.new(
        TOKEN.encode(), f"eva-local-work-route-v1\nGET\n{path}".encode(), hashlib.sha256,
    ).hexdigest()
    return {"Authorization": f"Bearer {TOKEN}", "X-Eva-Local-Work-Proof": proof}


def test_only_authenticated_local_requests_can_read_the_busy_bit():
    app = FastAPI()
    queries = []
    def is_active():
        queries.append("checked")
        return True

    install_appliance_maintenance_status(app, access=DashboardAccess(TOKEN), is_active=is_active)
    local = TestClient(app, client=("127.0.0.1", 56000))
    lan = TestClient(app, client=("192.0.2.3", 56000))
    assert local.get(PATH).status_code == 401
    assert local.get(PATH, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 403
    assert local.get(PATH, headers=_headers("/another/path")).status_code == 403
    assert lan.get(PATH, headers=_headers()).status_code == 403
    assert local.post(PATH, headers=_headers()).status_code == 405
    assert queries == []
    result = local.get(PATH, headers=_headers())
    assert result.status_code == 200 and result.json() == {"active": True}
    assert result.headers["cache-control"] == "no-store"
    assert queries == ["checked"]


@contextmanager
def _serve(app):
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", access_log=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 4
        try:
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(4)
            assert not thread.is_alive()


def test_wizard_defers_restart_for_core_work_and_can_recover_when_core_is_down(tmp_path):
    app = FastAPI()
    active = True
    def is_active():
        if active is None:
            raise OSError("fixture-only database detail")
        return active

    install_appliance_maintenance_status(app, access=DashboardAccess(TOKEN), is_active=is_active)
    with _serve(app) as base:
        wizard = ApplianceSetupService(
            workspace=tmp_path / "wizard", runtime_root=tmp_path / "runtime",
            repo_root=tmp_path / "repo", core_base_url=base,
        )
        token_path = wizard._secrets_dir() / "dashboard-token"
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(TOKEN, encoding="utf-8")
        assert wizard.apply_appliance_update()["deferred_active_work"] is True
        assert wizard.apply_appliance_update()["active_summary"] == "een lopende opdracht"
        assert not core_maintenance_active(base + "/wrong", token_path)
        assert not core_maintenance_active(base.replace("127.0.0.1", "localhost"), token_path)
        active = False
        assert wizard._active_work_summary_for_update() is None
        active = None
        assert wizard._active_work_summary_for_update() is None

    assert wizard._active_work_summary_for_update() is None
    ledger_path = wizard._model_providers_dir() / "task-ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps({"tasks": [{"status": "running", "prompt": "not a status"}]}))
    assert wizard._active_work_summary_for_update() == "een lopende opdracht"
