"""Rehearse the wall's local wake worker, opening and first reply in isolated Chromium."""

from __future__ import annotations

import base64
import math
from array import array
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.api.test_appliance_wizard import _paired_client, _service


def _envelope(pcm: bytes) -> list[float]:
    """RMS in 10 ms bins, independent of the microphone's high-pass filter phase."""
    samples = array("h", pcm)
    return [
        math.sqrt(sum(x * x for x in samples[i : i + 160]) / 160)
        for i in range(0, len(samples), 160)
    ]


def _opening_fit(expected: bytes, received: bytes) -> float:
    """Compare the full signal across pre-roll, Web Audio block offsets and end silence."""
    a, b = _envelope(expected), _envelope(received)
    norm = math.hypot(*a) * math.hypot(*b)
    assert norm > 0, "Empty synthetic speech or silent opening"

    def audible_span(envelope):
        threshold = max(envelope) * 0.04
        voiced = [i for i, x in enumerate(envelope) if x >= threshold]
        return voiced[-1] - voiced[0]

    assert abs(audible_span(a) - audible_span(b)) <= 8, (
        "Opening trimmed or extended by over 80 ms"
    )
    return max(
        sum(x * y for x, y in zip(a[max(0, -d) :], b[max(0, d) :])) / norm
        for d in range(-50, 51)
    )


_DISPLAY = r"""
window.EvaDisplayNative = { getAppVersion: () => '2.3.1' };
const fixtureCtx = new AudioContext({sampleRate:48000});
const output = fixtureCtx.createMediaStreamDestination();
navigator.mediaDevices.getUserMedia = async () => {
    fake.mics++;
    await fixtureCtx.resume();
    return output.stream.clone();
};
const send = window.fetch;
window.fetch = (url, opts) => {
    if (String(url).endsWith('/local-wake')) fake.wakeMs = Math.round(performance.now()-fake.startMs);
    return send(url, opts);
};
fake.play = async b64 => {
    await fixtureCtx.resume();
    let source;
    if (b64) {
        const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
        const samples = new Int16Array(bytes.buffer);
        source = fixtureCtx.createBufferSource();
        source.buffer = fixtureCtx.createBuffer(1, samples.length, 16000);
        source.buffer.getChannelData(0).set(Float32Array.from(samples, x => x / 32768));
    } else {
        source = fixtureCtx.createOscillator();
    }
    source.connect(output);
    const ended = new Promise(resolve => { source.onended = () => resolve(); });
    fake.startMs = performance.now();
    source.start();
    if (!b64) source.stop(fixtureCtx.currentTime + 1.15);
    await ended;
    source.disconnect();
};
"""


def verify_display_wake(
    browser, pcm_path: Path | None, reply: bytes, loopback: str
) -> None:
    origin = "http://127.0.0.1:8765"
    assets = {
        "/internal/v1/appliance/static/eva-wake-local.js": "application/javascript",
        "/internal/v1/appliance/static/eva-wake-local.wasm": "application/wasm",
        "/internal/v1/appliance/static/eva-wake-local.bin": "application/octet-stream",
    }
    served, calls, openings, handoffs, errors = [], [], [], [], []
    with TemporaryDirectory() as tmp, _paired_client(_service(Path(tmp))) as wizard:
        tapping = False

        def serve(route):
            request = route.request
            if not request.url.startswith(origin + "/"):
                errors.append("Unexpected external request")
                return route.abort()
            path = request.url[len(origin) :].split("?", 1)[0]
            if path == "/wand" or path.startswith("/internal/v1/appliance/static/"):
                asset_request = wizard.build_request("GET", path)
                if path.endswith((".wasm", ".bin")):
                    # The worker deliberately omits cookies for weights and model code.
                    asset_request.headers.pop("cookie", None)
                response = wizard.send(asset_request)
                if path in assets:
                    served.append(path)
                    content_type = response.headers.get("content-type", "").split(
                        ";", 1
                    )[0]
                    if response.status_code != 200 or content_type != assets[path]:
                        errors.append((path, response.status_code, content_type))
                    if response.headers.get(
                        "cache-control"
                    ) != "no-cache" or not response.headers.get("etag"):
                        errors.append(("Model asset may remain stale", path))
                return route.fulfill(
                    status=response.status_code,
                    headers=dict(response.headers),
                    body=response.content,
                )
            if path.endswith("/wake-check"):
                errors.append("Display sent audio for server wake detection")
                return route.abort()
            if path.endswith("/local-wake"):
                calls.append("handoff")
                handoffs.append(request.post_data_json)
                response = wizard.post(
                    path,
                    content=request.post_data_buffer,
                    headers={
                        k: request.headers[k]
                        for k in ("content-type", "origin", "sec-fetch-site")
                        if k in request.headers
                    },
                )
                if response.status_code != 200 or response.json() != {"ok": True}:
                    errors.append("Wizard rejected local wake handoff")
                return route.fulfill(status=response.status_code, json=response.json())
            if path.endswith("/stt"):
                calls.append("stt")
                openings.append(request.post_data_json)
                transcript = (
                    "Hé Eva, hoe laat is het?" if handoffs else "hoe laat is het?"
                )
                return route.fulfill(json={"ok": True, "transcript": transcript})
            if path.endswith("/voice-check") and (tapping or handoffs):
                return route.fulfill(json={"ok": True, "known": False})
            if b"audio_pcm_b64" in (request.post_data_buffer or b""):
                errors.append(("Unexpected audio upload", path))
            return route.fulfill(
                json={"config": {"wake_word_enabled": True}, "language": "nl-NL"}
            )

        def open_wall(*, worker=True):
            page = browser.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            # Worker fetches of WASM and weights belong to the context too.
            page.context.route("**/*", serve)
            encoded = base64.b64encode(reply).decode("ascii")
            setup = "" if worker else "window.Worker = undefined;"
            page.add_init_script(
                f"window.fixtureSpeech='{encoded}';\n" + loopback + _DISPLAY + setup
            )
            page.goto(origin + "/wand")
            return page

        # No worker must leave tap-to-talk functional without uploading room sound.
        page = open_wall(worker=False)
        page.wait_for_function(
            "() => document.getElementById('eva-voice-status').textContent.includes('lokaal wekwoord niet beschikbaar')",
            timeout=6000,
        )
        page.evaluate("fake.play(null)")
        page.wait_for_timeout(700)
        assert not calls and not errors and page.evaluate("fake.offers") == 0, (
            calls,
            errors,
        )
        tapping = True
        page.locator("#eva-orb-btn").click()
        page.evaluate("fake.play(null)")
        page.wait_for_function("() => fake.prompts.length === 1", timeout=6000)
        assert page.evaluate("fake.prompts") == ["hoe laat is het?"]
        assert calls == ["stt"] and not errors, (calls, errors)
        page.close()
        tapping = False
        calls.clear()
        openings.clear()

        page = open_wall()
        page.wait_for_function(
            """() => fake.mics===1 && document.getElementById('wake-toggle-btn').classList.contains('on') &&
                   document.getElementById('eva-voice-status').textContent.includes('luistert op dit scherm')""",
            timeout=7000,
        )
        page.evaluate("fake.play(null)")
        page.wait_for_timeout(1200)
        assert sorted(served) == sorted(assets) and not calls and not errors, (
            served,
            calls,
            errors,
        )
        assert page.evaluate("fake.offers") == 0
        print(
            "UniFi local worker, no idle upload and manual fallback verified",
            flush=True,
        )
        if pcm_path is None:
            page.close()
            return
        pcm = pcm_path.read_bytes()
        assert len(pcm) % 2 == 0 and 16000 <= len(pcm) <= 160000
        result = page.evaluate(
            """async pcm => {
            const heard = monitorReply(11000);
            await fake.play(pcm);
            const audio = await heard;
            return {audio, wakeMs:fake.wakeMs, prompts:fake.prompts, offers:fake.offers, mics:fake.mics};
        }""",
            base64.b64encode(pcm).decode("ascii"),
        )
        page.close()
        assert calls == ["handoff", "stt"] and not errors, (calls, errors)
        assert (
            result["prompts"] == ["hoe laat is het?"]
            and result["offers"] == result["mics"] == 1
        ), result
        assert handoffs[0]["client_id"] == openings[0]["client_id"]
        opening = base64.b64decode(openings[0]["audio_pcm_b64"], validate=True)
        assert opening.startswith(
            base64.b64decode(handoffs[0]["audio_pcm_b64"], validate=True)
        )
        fit = _opening_fit(pcm, opening)
        assert fit >= 0.9, ("Opening lost or duplicated speech", fit)
        print(
            "UniFi local wake and uninterrupted opening",
            result,
            "envelope fit",
            round(fit, 3),
            flush=True,
        )
