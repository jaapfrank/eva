"""Measure overlapping passive status requests in the real Stage browser."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread

from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
import uvicorn

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from tests.api.test_appliance_wizard import _service

STATUS = "/internal/v1/appliance/living/state"
ANSWER = "Dit is het bevestigde antwoord van de testbron."


def main() -> None:
    core_requests = []
    release_reply = Event()

    class Core(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):  # noqa: N802
            core_requests.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            assert release_reply.wait(10)
            self.wfile.write(json.dumps({"contract": "EvaInternalGroundedReply/v1", "text": ANSWER}).encode() + b"\n")
            self.wfile.flush()

    with (TemporaryDirectory() as path,
          ThreadingHTTPServer(("127.0.0.1", 0), Core) as core,
          socket.socket() as listener):
        Thread(target=core.serve_forever, daemon=True).start()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        svc = _service(Path(path))
        svc.core_base_url = f"http://127.0.0.1:{core.server_port}"
        svc._runtime_health = lambda: {  # type: ignore[method-assign]
            "core_alive": True, "core_ready": True, "dashboard_ready": True, "model_ready": True,
        }
        pair_code = svc.initial_pairing_code()
        (svc._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-stage-fixture")
        svc.dry_run_apply = False
        hub = svc._integration_hub()
        task = hub.start_task_entry(prompt="Bestaande expliciete testtaak", channel="🛠️ Zelfstandig werk")
        app = create_appliance_wizard_app(svc)
        pending = started = peak = 0
        measure = True

        @app.middleware("http")
        async def hold_status(request, call_next):
            nonlocal pending, started, peak
            if request.url.path != STATUS or not measure:
                return await call_next(request)
            started += 1
            pending += 1
            peak = max(peak, pending)
            try:
                if started > 1:
                    await asyncio.sleep(1.7)
                return await call_next(request)
            finally:
                pending -= 1

        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ["EVA_FIXTURE_CHROMIUM"],
                                             args=["--no-sandbox", "--disable-gpu"])
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    page.route("**/*", lambda route: route.continue_() if
                               route.request.url.startswith(origin + "/") else route.abort())
                    pair = page.request.post(origin + "/internal/v1/appliance/pair",
                                             headers={"Origin": origin}, data={"code": pair_code})
                    assert pair.status == 204
                    with page.expect_response(lambda r: r.url.endswith(STATUS)) as boot:
                        page.goto(origin + "/", wait_until="domcontentloaded")
                    assert boot.value.json()["tasks"]["active_count"] == 1
                    page.locator("#btn-audio-toggle").click()
                    page.locator("#talk-input").fill("Zeg even hallo.")
                    page.locator("#btn-send").click()
                    page.wait_for_timeout(4100)
                    measured_count, measured_peak = started, peak
                    assert len(core_requests) == 1
                    measure = False
                    hub.finish_task_entry(task, status="completed", outcome="Testtaak klaar")
                    with page.expect_response(lambda r: r.url.endswith(STATUS)) as after:
                        release_reply.set()
                        page.locator("#eva-subtitle").filter(has_text=ANSWER).wait_for()
                    assert after.value.json()["tasks"]["active_count"] == 0
                    page.locator("#btn-send:enabled").wait_for()
                    print(f"Stage GET requests while waiting: {measured_count}; peak overlap: {measured_peak}", flush=True)
                    assert measured_count >= 2
                    assert measured_peak == 1
                finally:
                    release_reply.set()
                    browser.close()
        finally:
            release_reply.set()
            server.should_exit = True
            worker.join(5)
            core.shutdown()


if __name__ == "__main__":
    main()
