"""Exercise the paired Wizard's real browser-to-Core contact path in isolation."""

from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread

from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright  # pyright: ignore[reportMissingImports]
import uvicorn

from tests.native_runtime import prepare_native_tests

prepare_native_tests()

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from tests.api.test_appliance_wizard import _service

PATH = "/internal/v1/dashboard/conversation/respond"
DRAFT = "Het blijft droog."
CONFIRMED = "Vanaf drie uur verwacht de bron regen."


def main() -> None:
    calls: Counter[str] = Counter()
    open_tail = Event()
    release_final = Event()
    release_tail = Event()

    class Core(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):  # noqa: N802
            assert self.path == PATH
            question = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["text"]
            calls[question] += 1
            if question == "Status 503" and calls[question] == 1:
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if question == "Geen stream" else "application/x-ndjson")
            self.end_headers()
            if question == "Geen stream":
                rows = [{"contract": "EvaInternalGroundedReply/v1", "text": DRAFT}]
            else:
                rows = [{"contract": "EvaTextDelta/v1", "text": DRAFT}]
                if question in {"Status 503", "Bevestigd"}:
                    rows.append({"contract": "EvaInternalGroundedReply/v1", "text": CONFIRMED,
                                 "provider": "fixture"})
                if question == "Leeg slot":
                    rows.append({"contract": "EvaInternalGroundedReply/v1", "text": ""})
                if question == "Gebruikslimiet":
                    rows.append({"contract": "EvaTextStreamError/v1", "code": "provider_rate_limited"})
            for index, row in enumerate(rows):
                if question == "Bevestigd" and index == 1:
                    assert release_final.wait(8)
                self.wfile.write(json.dumps(row).encode() + b"\n")
                self.wfile.flush()
            if question == "Bevestigd":
                open_tail.set()
                release_tail.wait(10)

    results = {}
    with (TemporaryDirectory() as path,
          ThreadingHTTPServer(("127.0.0.1", 0), Core) as core,
          socket.socket() as listener):
        Thread(target=core.serve_forever, daemon=True).start()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        service = _service(Path(path))
        service.core_base_url = f"http://127.0.0.1:{core.server_port}"
        key = service.initial_pairing_code()
        (service._secrets_dir() / "dashboard-token").write_text("test-dashboard-token-contact-fixture")
        service.dry_run_apply = False
        server = uvicorn.Server(uvicorn.Config(create_appliance_wizard_app(service), log_level="error"))
        work = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        work.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.environ["EVA_FIXTURE_CHROMIUM"],
                                            args=["--no-sandbox", "--disable-gpu"])
                try:
                    page = browser.new_page()
                    page.route("**/*", lambda route: route.continue_() if
                               route.request.url.startswith(origin + "/") else route.abort())
                    pair = page.request.post(origin + "/internal/v1/appliance/pair",
                                             headers={"Origin": origin}, data={"code": key})
                    assert pair.status == 204
                    page.goto(origin + "/beheer", wait_until="domcontentloaded")
                    page.locator('[data-tab="5"]').click()
                    box, send = page.locator("#live-chat-in"), page.locator("#live-chat-send")
                    out, status = page.locator("#live-chat-out"), page.locator("#msg-live-chat")
                    for question in ("Status 503", "Alleen concept", "Leeg slot", "Gebruikslimiet", "Geen stream", "Bevestigd"):
                        box.fill(question)
                        send.click()
                        if question == "Bevestigd":
                            page.locator("#live-chat-send:disabled").wait_for()
                            box.press("Enter")  # Do not start a second turn during this one.
                            release_final.set()
                            assert open_tail.wait(3)
                        ready = True
                        try:
                            page.locator("#live-chat-send:enabled").wait_for(timeout=1600)
                        except BrowserTimeout:
                            ready = False
                        results[question] = (calls[question], out.inner_text(), status.inner_text(), ready)
                    print(json.dumps(results, ensure_ascii=False), flush=True)
                finally:
                    release_tail.set()
                    browser.close()
        finally:
            release_final.set()
            release_tail.set()
            server.should_exit = True
            work.join(4)
            core.shutdown()

    assert all(n == 1 and ready for n, _, _, ready in results.values()), results
    for question in ("Status 503", "Alleen concept", "Leeg slot", "Gebruikslimiet", "Geen stream"):
        _, text, status, _ = results[question]
        assert "geen bevestigd antwoord" in text.lower() and DRAFT not in text and "geslaagd" not in status, results
    assert "gebruikslimiet" in results["Gebruikslimiet"][2].lower(), results
    _, text, status, _ = results["Bevestigd"]
    assert text == CONFIRMED and "geslaagd" in status, results


if __name__ == "__main__":
    main()
