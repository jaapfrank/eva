"""Measure runtime status probes through the actual paired Wizard HTTP route."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from eva.operations.appliance_setup import ApplianceSetupService
from tests.api.test_appliance_wizard import _paired_client


def test_cold_appliance_status_only_probes_dashboard_when_needed(tmp_path: Path):
    calls: list[str] = []
    dashboard = "/internal/v1/dashboard/status"
    results = {"/healthz": 200, "/readyz": 200, "/health": 200, dashboard: 200}

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            calls.append(self.path)
            body = json.dumps({
                "ready": True, "status": "healthy", "database": "fixture",
                "model_provider": "fixture",
            }).encode()
            self.send_response(results[self.path])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    runtime = tmp_path / "runtime"
    (runtime / "secrets").mkdir(parents=True)
    (runtime / "runtime.env").write_text("", encoding="utf-8")
    token = runtime / "secrets" / "dashboard-token"
    token.write_text("fixture", encoding="utf-8")
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}"
        svc = ApplianceSetupService(
            workspace=tmp_path / "workspace", runtime_root=runtime,
            repo_root=Path(__file__).resolve().parents[3], codex_auth_file=tmp_path / "missing",
            dry_run_apply=True, core_base_url=url, hindsight_url=url, dashboard_proxy_url=url,
        )

        def runtime_status():
            response = client.get("/internal/v1/appliance/status")
            assert response.status_code == 200
            return response.json()["runtime"]

        status_checks = ["/healthz", "/readyz", "/health"]
        try:
            with _paired_client(svc) as client:
                calls.clear()
                backed_by_core = runtime_status()
                assert backed_by_core["dashboard_proxy_ready"] and backed_by_core["core_ready"]
                assert calls == status_checks

                # Missing token means the distinct dashboard path must be checked.
                token.unlink()
                calls.clear()
                assert backed_by_core == runtime_status()
                assert calls == [*status_checks, dashboard]

                # Core health failure must also use the existing dashboard fallback.
                token.write_text("fixture", encoding="utf-8")
                results["/healthz"] = 503
                calls.clear()
                assert runtime_status() == {**backed_by_core, "core_alive": False}
                assert calls == [*status_checks, dashboard]

                results[dashboard] = 503
                calls.clear()
                assert runtime_status() == {
                    **backed_by_core, "core_alive": False, "dashboard_proxy_ready": False,
                }
                assert calls == [*status_checks, dashboard]
        finally:
            server.shutdown()
            worker.join()
