"""Measure overlapping passive status requests in the real Stage and wall browsers."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic

from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
import uvicorn

from tests.native_runtime import prepare_native_tests

# Each isolated browser step can use its own virtual environment.
prepare_native_tests()

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from tests.api.test_appliance_wizard import _service

STAGE_STATUS = "/internal/v1/appliance/living/state"
WALL_STATUS = "/internal/v1/appliance/wall-dashboard/snapshot"
ANSWER = "Dit is het bevestigde antwoord van de testbron."


def check_polling(*, wall: bool) -> None:
    status_path = WALL_STATUS if wall else STAGE_STATUS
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
        stale_ready, release_stale = Event(), Event()

        @app.middleware("http")
        async def hold_status(request, call_next):
            nonlocal pending, started, peak
            if request.url.path != status_path:
                return await call_next(request)
            if not measure:
                response = await call_next(request)
                response.headers["X-Eva-Fixture-Snapshot"] = "fresh"
                return response
            started += 1
            pending += 1
            peak = max(peak, pending)
            try:
                if not wall and started == 2:
                    response = await call_next(request)
                    response.headers["X-Eva-Fixture-Snapshot"] = "stale"
                    stale_ready.set()
                    assert await asyncio.to_thread(release_stale.wait, 8)
                    return response
                if started > 1:
                    await asyncio.sleep(3.2 if wall else 1.7)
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
                    if wall:
                        page.route("**/living/speech", lambda route: route.fulfill(status=503))
                        page.add_init_script("Object.defineProperty(window, 'speechSynthesis', {value: null});")
                    with page.expect_response(lambda r: r.url.endswith(status_path)) as boot:
                        page.goto(origin + ("/wand" if wall else "/"), wait_until="domcontentloaded")
                    if wall:
                        assert any(t["status"] == "running" for t in boot.value.json()["live_tasks"]["items"])
                        page.locator("#eva-quick-input").fill("Zeg even hallo.")
                        page.locator("#eva-quick-input").press("Enter")
                    else:
                        assert boot.value.json()["tasks"]["active_count"] == 1
                        page.locator("#btn-audio-toggle").click()
                        page.locator("#talk-input").fill("Zeg even hallo.")
                        page.locator("#btn-send").click()
                    page.wait_for_timeout(8500 if wall else 4100)
                    measured_count, measured_peak = started, peak
                    assert len(core_requests) == 1
                    if not wall:
                        assert stale_ready.is_set(), "Stage fixture did not capture an earlier snapshot"
                    hub.finish_task_entry(task, status="completed", outcome="Testtaak klaar")
                    measure = False
                    started_fresh = monotonic()
                    selector = "#eva-reply-text" if wall else "#eva-subtitle"
                    with page.expect_response(lambda r: r.url.endswith(status_path)
                                              and r.headers.get("x-eva-fixture-snapshot") == "fresh",
                                              timeout=1200 if wall else 5000) as after:
                        if not wall:
                            with page.expect_response(
                                lambda r: r.headers.get("x-eva-fixture-snapshot") == "stale",
                            ) as stale:
                                release_stale.set()
                            assert stale.value.json()["tasks"]["active_count"] == 1
                        release_reply.set()
                        page.locator(selector).filter(has_text=ANSWER).wait_for(timeout=4000)
                    if wall:
                        assert not any(t["status"] == "running" for t in after.value.json()["live_tasks"]["items"])
                        assert monotonic() - started_fresh < 1.3
                        page.locator("#eva-live-work").wait_for(state="hidden", timeout=2500)
                        assert measured_count < 6
                    else:
                        assert after.value.json()["tasks"]["active_count"] == 0
                        page.locator("#btn-send:enabled").wait_for()
                    print(f"{'Wall' if wall else 'Stage'} GET requests while waiting: {measured_count}; "
                          f"peak overlap: {measured_peak}", flush=True)
                    assert measured_count >= 2
                    assert measured_peak == 1
                finally:
                    release_reply.set()
                    browser.close()
        finally:
            release_stale.set()
            release_reply.set()
            server.should_exit = True
            worker.join(5)
            core.shutdown()


if __name__ == "__main__":
    check_polling(wall=False)
    check_polling(wall=True)
