"""One real Wizard/browser/WebRTC rehearsal with isolated sources and speech."""

from contextlib import ExitStack
import base64
import ctypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, local
from urllib.request import Request, urlopen
import wave

import espeakng_loader  # pyright: ignore[reportMissingImports]
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]

from tests.native_runtime import prepare_native_tests

prepare_native_tests()

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.operations.appliance_realtime_voice import _LoopbackEvaVoiceBridge
from test_wall_voice_browser import clip_bytes, injection, instrument_wall
from tests.api.test_appliance_wizard import _service

WEATHER = "Neem ik vanmiddag een paraplu mee?"
CALENDAR = "Wat staat er morgen in de gezinsagenda?"
INBOX = "Welke ongelezen berichten heb ik?"
CONFIRMED = "Vanaf drie uur wordt regen verwacht."
UNCONFIRMED = "Ik heb geen bevestigd antwoord ontvangen."
RATE_LIMITED = "Mijn taalmodel meldde tijdelijk een gebruikslimiet. " + UNCONFIRMED
CASES = {WEATHER: CONFIRMED, CALENDAR: UNCONFIRMED, INBOX: RATE_LIMITED}
CASE_NAMES = {WEATHER: "delayed_source", CALENDAR: "missing_final", INBOX: "model_rate_limit"}


def spoken_samples() -> dict[str, bytes]:
    """Render the expected Dutch replies offline, without calling a model."""
    lib = ctypes.CDLL(espeakng_loader.get_library_path())
    callback_type = ctypes.CFUNCTYPE(
        ctypes.c_int, ctypes.POINTER(ctypes.c_short), ctypes.c_int, ctypes.c_void_p,
    )
    lib.espeak_Initialize.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    lib.espeak_SetSynthCallback.argtypes = [callback_type]
    lib.espeak_Synth.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint, ctypes.c_int, ctypes.c_uint,
        ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p,
    ]
    rate = lib.espeak_Initialize(2, 0, Path(espeakng_loader.get_data_path()).parent.as_posix().encode(), 0)
    assert rate > 0 and lib.espeak_SetVoiceByName(b"nl") == 0
    parts: list[bytes] = []

    @callback_type
    def collect(samples, count, _events):
        if samples and count:
            parts.append(ctypes.string_at(samples, count * 2))
        return 0

    lib.espeak_SetSynthCallback(collect)
    clips = {}
    try:
        for answer in CASES.values():
            parts.clear()
            encoded = answer.encode()
            assert lib.espeak_Synth(encoded, len(encoded) + 1, 0, 1, 0, 1, None, None) == 0
            assert lib.espeak_Synchronize() == 0
            pcm = b"".join(parts)
            assert len(pcm) > rate
            out = io.BytesIO()
            with wave.open(out, "wb") as wav:
                wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                wav.writeframes(pcm)
            clips[answer] = out.getvalue()
    finally:
        lib.espeak_Terminate()
    return clips


def main() -> None:
    clips = spoken_samples()
    calls = []
    release_tail = {question: Event() for question in (WEATHER, INBOX)}
    tail_finished = {question: Event() for question in release_tail}
    browser_spoke = []
    completed = local()

    class SourceServer(ThreadingHTTPServer):
        def shutdown_request(self, request):
            super().shutdown_request(request)
            question = getattr(completed, "question", None)
            if question in tail_finished:
                tail_finished[question].set()

    class CoreSource(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):  # noqa: N802
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            question = data["text"]
            calls.append((self.path, question, data.get("audience_mode")))
            assert self.path == "/internal/v1/dashboard/conversation/room-respond"
            assert question in CASES and data["audience_mode"] == "guest"
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            draft = {"contract": "EvaTextDelta/v1", "text": "VOORLOPIG: nog niet bevestigd."}
            self.wfile.write(json.dumps(draft).encode() + b"\n")
            self.wfile.flush()
            if question == WEATHER:
                # A normal lookup survives the former 4.5-second handoff.
                assert not release_tail[question].wait(4.65)
                final = {"contract": "EvaInternalGroundedReply/v1", "text": CONFIRMED}
            elif question == INBOX:
                final = {"contract": "EvaTextStreamError/v1", "code": "provider_rate_limited"}
            else:
                return
            # A duplicate late terminal record must not become a second reply.
            record = json.dumps(final).encode() + b"\n"
            self.wfile.write(record * (2 if question == WEATHER else 1))
            self.wfile.flush()
            release_tail[question].wait(3.0)
            completed.question = question

    with ExitStack() as cleanup:
        for gate in release_tail.values():
            cleanup.callback(gate.set)
        root = Path(cleanup.enter_context(TemporaryDirectory()))
        source = cleanup.enter_context(SourceServer(("127.0.0.1", 0), CoreSource))
        source_thread = Thread(target=source.serve_forever, daemon=True)
        source_thread.start()
        cleanup.callback(source.shutdown)
        service = _service(root)
        service.core_base_url = f"http://127.0.0.1:{source.server_port}"
        (service._secrets_dir() / "dashboard-token").write_text("fixture-dashboard-token-not-for-production-01")
        bridge = _LoopbackEvaVoiceBridge(service._execute_codex_voice_delegation)
        lease = bridge.new_worker()
        lease.activate("wall-source-fixture", is_worker_alive=lambda: True, lifetime_seconds=45)
        endpoint = bridge.ensure_started().rstrip("/") + "/responses"
        assert bridge._server is not None
        cleanup.callback(bridge._server.server_close)
        cleanup.callback(bridge._server.shutdown)
        cleanup.callback(lease.revoke)
        origin = "http://127.0.0.1:8765"
        wiz = cleanup.enter_context(TestClient(
            create_appliance_wizard_app(service), base_url=origin, headers={"origin": origin},
            client=("127.0.0.1", 51000),
        ))
        assert wiz.post("/internal/v1/appliance/pair", json={"code": service.initial_pairing_code()}).status_code == 204

        def route_local(route):
            path = route.request.url.removeprefix(origin)
            if path == route.request.url:
                return route.abort()
            if path == "/__fixture_voice":
                question = route.request.post_data_json["question"]
                body = json.dumps({"input": [{"role": "user", "content": question}]}).encode()
                req = Request(endpoint, data=body, headers={"X-Eva-Voice-Bridge": lease.secret}, method="POST")
                with urlopen(req, timeout=16) as res:
                    events = [json.loads(line[6:]) for line in res.read().decode().splitlines() if line.startswith("data: ")]
                replies = [e["delta"] for e in events if e["type"] == "response.output_text.delta"]
                assert replies == [CASES[question]]
                browser_spoke.extend(replies)
                return route.fulfill(status=200, content_type="audio/wav", body=clips[replies[0]])
            if "proactive" in path or "memory" in path or "poll" in path:
                return route.fulfill(status=200, json={"config": {"wake_word_enabled": False}, "language": "nl-NL"})
            content = route.request.post_data_buffer
            headers = {"content-type": route.request.headers.get("content-type", "")} if content else {}
            res = wiz.request(route.request.method, path, content=content, headers=headers)
            content_type = res.headers.get("content-type", "application/json")
            if path == "/wand":
                assert res.status_code == 200 and "eva-quick-input" in res.text
                return route.fulfill(status=200, content_type=content_type, body=instrument_wall(res.text))
            return route.fulfill(status=res.status_code, content_type=content_type, body=res.content)

        pw = cleanup.enter_context(sync_playwright())
        browser = cleanup.enter_context(pw.chromium.launch(
            executable_path=os.environ.get("EVA_FIXTURE_CHROMIUM"),
            args=["--no-sandbox", "--disable-dev-shm-usage", "--use-fake-device-for-media-stream",
                  "--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required"],
        ))
        encoded = json.dumps(base64.b64encode(clip_bytes).decode("ascii"))
        page = browser.new_page()
        page.route("**/*", route_local)
        page.add_init_script(f"window.fixtureSources=true;window.fixtureSpeech={encoded};\n" + injection)
        for question, answer in CASES.items():
            page.goto(origin + "/wand")
            # Navigation finishes before the asynchronous Wizard snapshot.
            # Start the timed request only once the real voice selection is visible.
            page.wait_for_function(
                "document.getElementById('wall-engine').dataset.engine === 'chatgpt'", timeout=5000,
            )
            played = page.evaluate("""async question => {
              const push = fake.prompts.push.bind(fake.prompts);
              fake.prompts.push = (...values) => {
                if (!fake.prompts.length) window.firstChannel = fake.rtc;
                return push(...values);
              };
              const heard = monitorReply(12500);
              wallFixture.start({wokenByVoice:true,initialPrompt:question});
              const sample = await heard;
              return {...sample, prompts:[...fake.prompts], sends:fake.replies.length,
                      offers:fake.offers, open:fake.rtc === window.firstChannel && fake.rtc.readyState === 'open'};
            }""", question)
            assert played["prompts"] == [question] and played["sends"] == 1 and browser_spoke[-1] == answer, played
            assert played["offers"] == 1 and played["open"] is True, played
            if question in release_tail:
                assert not tail_finished[question].is_set(), "Playback waited for Core HTTP closure after a final outcome"
                release_tail[question].set()
            if question == WEATHER:
                assert played["firstAudioMs"] >= 4650
                assert tail_finished[question].wait(2)
                # Keep the actual page alive past another former handoff period.
                after = page.evaluate("""async () => {
                  await new Promise(resolve => setTimeout(resolve, 5000));
                  return {sameChannel:fake.rtc === window.firstChannel && fake.rtc.readyState === 'open', offers:fake.offers,
                          prompts:fake.prompts.length, sends:fake.replies.length};
                }""")
                assert after == {"sameChannel": True, "offers": 1, "prompts": 1, "sends": 1}, after
                played["afterTail"] = after
            print(json.dumps({"case": CASE_NAMES[question], **played},
                             ensure_ascii=False), flush=True)
            page.evaluate("wallFixture.stop('test only')")
        page.close()
        assert browser_spoke == list(CASES.values())
        assert calls == [("/internal/v1/dashboard/conversation/room-respond", q, "guest") for q in CASES]
        assert service._tasks_stage_summary()["items"] == []


if __name__ == "__main__":
    main()
