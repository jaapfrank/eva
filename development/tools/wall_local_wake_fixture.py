"""Rehearse the wall's local wake worker, opening and first reply in isolated Chromium."""

from __future__ import annotations

import base64
import math
from array import array
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.api.test_appliance_wizard import _paired_client, _service


def _envelope(pcm: bytes, samples_per_bin: int = 160) -> list[float]:
    """RMS in 10 ms bins, independent of the microphone's high-pass filter phase."""
    samples = array("h", pcm)
    return [
        math.sqrt(sum(x * x for x in samples[i : i + samples_per_bin]) / samples_per_bin)
        for i in range(0, len(samples), samples_per_bin)
    ]


def _opening_fit(expected: bytes, received: bytes, *, peer: bool = False) -> float:
    """Compare the full signal across pre-roll, Web Audio block offsets and end silence."""
    a, b = _envelope(expected), _envelope(received, 480 if peer else 160)
    norm = math.hypot(*a) * math.hypot(*b)
    assert norm > 0, "Empty synthetic speech or silent opening"

    def active(envelope):
        threshold = max(envelope) * 0.04
        voiced = [i for i, x in enumerate(envelope) if x >= threshold]
        return envelope[voiced[0] : voiced[-1] + 1]

    # The remote peer hears a muted track while signaling completes.
    a, b = active(a), active(b)
    fit = max(
        sum(x * y for x, y in zip(a[max(0, -d) :], b[max(0, d) :])) / norm
        for d in range(-50, 51)
    )
    if fit < 0.9 or abs(len(a) - len(b)) > 8:
        # Keep the location of any stalls visible, even if an endpoint drifts.
        for envelope in (a, b):
            peak = max(envelope)
            print("Synthetic envelope (10 ms)", "".join(
                " .-+#"[min(4, int(12*v/peak))] for v in envelope
            ), flush=True)
    print("Active opening (ms)", len(a)*10, len(b)*10, flush=True)
    assert abs(len(a) - len(b)) <= 8, (
        "Opening trimmed or extended by over 80 ms", len(a)*10, len(b)*10, fit
    )
    return fit


_PEER_METER = b"""
class PeerMeter extends AudioWorkletProcessor {
    process(inputs, outputs) {
        const channel = inputs[0][0] ?? outputs[0][0];
        // Post one native 10 ms block at a time, carrying the remainder
        // across render quanta. Never fill in missing frames.
        if (this.next !== currentFrame) this.used = 0;
        this.next = currentFrame + channel.length;
        for (let i = 0; i < channel.length; i++) {
            if (!this.used) this.block = new Int16Array(480);
            this.block[this.used++] = Math.max(-32768, Math.min(32767, channel[i] * 32768));
            if (this.used === this.block.length) {
                const pcm = this.block;
                const frame = currentFrame + i + 1 - pcm.length;
                this.port.postMessage({frame, pcm}, [pcm.buffer]);
                this.used = 0;
            }
        }
        return true;
    }
}
registerProcessor('fixture-peer-meter', PeerMeter);
"""


_DISPLAY = r"""
window.EvaDisplayNative = { getAppVersion: () => '2.3.1' };
fake.sessionId = 'rt_cdx_' + 'a'.repeat(32);
// Use a real-time output context as the synthetic microphone clock.
const fixtureCtx = new AudioContext({sampleRate:48000, sinkId:{type:'none'}});
const Worklet = window.AudioWorkletNode;
window.AudioWorkletNode = class extends Worklet {
    constructor(...args) {
        super(...args);
        if (args[1] === 'eva-vad-worklet') fake.wakeClock = this.context;
    }
};
const output = fixtureCtx.createMediaStreamDestination();
navigator.mediaDevices.getUserMedia = async () => {
    fake.mics++;
    await fixtureCtx.resume();
    return output.stream.clone();
};
const send = window.fetch;
window.fetch = (url, opts) => {
    if (String(url).endsWith('/local-wake')) fake.wakeMs = Math.round(performance.now()-fake.startMs);
    if (String(url).endsWith('/webrtc')) {
        const {client_id, model, voice} = JSON.parse(opts.body);
        fake.offerClient = client_id;
        fake.offerChoice = [String(url), model, voice];
    }
    if (String(url).endsWith('/voice-check')) {
        const {monitor_only, client_id} = JSON.parse(opts.body);
        fake.probes ??= [];
        fake.probes.push({monitor_only, client_id});
    }
    return send(url, opts);
};
// Inspect what a second, real WebRTC peer decodes, independently of the sender.
fake.capture = async (peer, ctx, out, reply) => {
    fake.reply = () => {
        const source = ctx.createBufferSource();
        source.buffer = reply;
        source.connect(out);
        fake.replies.push(performance.now());
        source.start();
    };
    // Finish loading before SDP negotiation. A late attachment would miss
    // the beginning without leaving a gap between the recorded blocks.
    // Measure decoded samples on an independent clock at the Opus
    // rate. Downsampling on the playout thread adds another timing boundary.
    const input = new AudioContext({sampleRate:48000});
    await input.suspend();
    if (input.sampleRate !== 48000) throw new Error('Unexpected fixture clock');
    await input.audioWorklet.addModule('/fixture-peer-meter.js');
    peer.ontrack = async ({track, receiver}) => {
        // Balance receiver acceleration against stretching during startup.
        // This is a target on the measuring peer, not the wall's playback.
        receiver.jitterBufferTarget = 50;
        const mic = input.createMediaStreamSource(new MediaStream([track]));
        const meter = new AudioWorkletNode(input, 'fixture-peer-meter');
        const chunks = [];
        let nextFrame;
        fake.captureGap = null;
        meter.port.onmessage = ({data:{frame, pcm}}) => {
            if (nextFrame !== undefined && frame !== nextFrame) {
                fake.captureGap ??= {expected:nextFrame, actual:frame};
            }
            nextFrame = frame + pcm.length;
            if (fake.firstUplinkMs === undefined && pcm.some(x=>Math.abs(x)>600)) {
                fake.firstUplinkMs = Math.round(performance.now()-fake.startMs);
            }
            chunks.push(String.fromCharCode(...new Uint8Array(pcm.buffer)));
        };
        fake.peerStats = async () => {
            for (const stat of (await peer.getStats()).values()) {
                if (stat.type === 'inbound-rtp' && stat.kind === 'audio') {
                    const {packetsLost, concealedSamples, silentConcealedSamples, insertedSamplesForDeceleration,
                           removedSamplesForAcceleration} = stat;
                    return {targetMs:receiver.jitterBufferTarget, packetsLost, concealedSamples,
                            silentConcealedSamples, insertedSamplesForDeceleration,
                            removedSamplesForAcceleration};
                }
            }
        };
        fake.drain = () => {
            if (fake.captureGap) throw new Error('Missing audio worklet blocks ' + JSON.stringify(fake.captureGap));
            return btoa(chunks.splice(0).join(''));
        };
        mic.connect(meter);
        meter.connect(input.destination);
        await input.resume();
    };
};
// Inspect the synthetic sender independently to localize any lost audio.
const start = AudioBufferSourceNode.prototype.start;
fake.sent = [];
AudioBufferSourceNode.prototype.start = function(...args) {
    if (this.context !== fixtureCtx && this.buffer?.sampleRate === 16000) {
        fake.graph = [fixtureCtx.sampleRate, this.context.sampleRate, this.buffer.sampleRate];
        fake.openingClock = this.context;
        const samples = Int16Array.from(this.buffer.getChannelData(0), v => v * 32768);
        for (let i=0; i<samples.length; i+=4096)
            fake.sent.push(String.fromCharCode(...new Uint8Array(samples.slice(i,i+4096).buffer)));
    }
    return start.apply(this,args);
};
const replaceTrack = RTCRtpSender.prototype.replaceTrack;
fake.swaps = [];
RTCRtpSender.prototype.replaceTrack = async function(track) {
    fake.original ??= this.track;
    fake.swaps.push({restored:track===fake.original, muted:!fake.original.enabled});
    return replaceTrack.call(this,track);
};
// Keep the test signal alive across forced GC, and fail if its audio clock stalls.
fake.playing = new Set();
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
    fake.playing.add(source);
    let deadline;
    try {
        const ended = new Promise((resolve, reject) => {
            source.onended = () => resolve();
            deadline = setTimeout(() => reject(new Error(
                'Synthetic audio stalled: ' + fixtureCtx.state + ' at ' + fixtureCtx.currentTime
            )), 5000 + 1000 * (source.buffer?.duration ?? 1.15));
        });
        fake.startMs = performance.now();
        source.start();
        if (!b64) source.stop(fixtureCtx.currentTime + 1.15);
        await ended;
    } finally {
        clearTimeout(deadline);
        source.onended = null;
        source.disconnect();
        fake.playing.delete(source);
    }
};
"""


@contextmanager
def _worklet_origin(wizard):
    # Chromium loads AudioWorklet modules outside Playwright's intercepted routes.
    # Never depend on a locally installed Eva or a specific port.
    path = "/internal/v1/appliance/static/vad-worklet.js"
    asset = wizard.get(path)
    assert asset.status_code == 200 and b"registerProcessor" in asset.content

    class Worklet(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/fixture-peer-meter.js":
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Content-Length", str(len(_PEER_METER)))
                self.end_headers()
                self.wfile.write(_PEER_METER)
                return
            if self.path != path:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", asset.headers["content-type"])
            self.send_header("Content-Length", str(len(asset.content)))
            self.end_headers()
            self.wfile.write(asset.content)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Worklet) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def verify_display_wake(browser, pcm_path: Path, reply: bytes, loopback: str) -> None:
    assets = {
        "/internal/v1/appliance/static/eva-wake-local.js": "application/javascript",
        "/internal/v1/appliance/static/eva-wake-local.wasm": "application/wasm",
        "/internal/v1/appliance/static/eva-wake-local.bin": "application/octet-stream",
    }
    served, calls, handoffs, errors = [], [], [], []
    with (
        TemporaryDirectory() as tmp,
        _paired_client(_service(Path(tmp))) as wizard,
        _worklet_origin(wizard) as origin,
    ):
        tapping = cold = False
        # The real wall must know which backend owns the opening before it starts.
        snapshot_path = "/internal/v1/appliance/wall-dashboard/snapshot"
        voice = wizard.get(snapshot_path).json()["realtime_voice"]
        choice = [voice.get("selected_model") or voice["model"], voice.get("selected_voice") or voice["voice"]]
        assert choice[0].startswith("gpt-") and choice[1]

        def serve(route):
            request = route.request
            if not request.url.startswith(origin + "/"):
                errors.append("Unexpected external request")
                return route.abort()
            path = request.url[len(origin) :].split("?", 1)[0]
            if path == "/fixture-peer-meter.js":
                return route.fulfill(content_type="application/javascript", body=_PEER_METER)
            if path == snapshot_path:
                return route.fulfill(json={"config": {"wake_word_enabled": not cold},
                                           "language": "nl-NL", "realtime_voice": voice})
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
            if path.endswith("/realtime/closure"):
                errors.append("Unexpected second model call")
                return route.abort()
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
                        "host": origin.removeprefix("http://"),
                        **{k: request.headers[k] for k in ("content-type", "origin", "sec-fetch-site")
                           if k in request.headers},
                    },
                )
                if response.status_code != 200 or response.json() != {"ok": True}:
                    errors.append("Wizard rejected local wake handoff")
                return route.fulfill(status=response.status_code, json=response.json())
            if path.endswith("/stt"):
                calls.append("stt")
                errors.append("Realtime opening invoked a second speech recognizer")
                return route.abort()
            if path.endswith("/voice-check") and (tapping or handoffs):
                return route.fulfill(json={"ok": True, "known": False})
            if b"audio_pcm_b64" in (request.post_data_buffer or b""):
                errors.append(("Unexpected audio upload", path))
            return route.fulfill(
                json={"config": {"wake_word_enabled": not cold}, "language": "nl-NL"}
            )

        def open_wall(*, worker=True, recover=False):
            page = browser.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            # Worker fetches of WASM and weights belong to the context too.
            page.context.route("**/*", serve)
            encoded = base64.b64encode(reply).decode("ascii")
            setup = "" if worker else "window.Worker = undefined;"
            if recover:
                setup += """
                const actualGet = navigator.mediaDevices.getUserMedia;
                fake.transientErrors=0;
                navigator.mediaDevices.getUserMedia=async opts=>{
                    if (fake.transientErrors<2) {
                        fake.transientErrors++;
                        throw new DOMException('busy','NotReadableError');
                    }
                    return actualGet(opts);
                };
                """
            page.add_init_script(
                f"window.fixtureSpeech='{encoded}';\n" + loopback + _DISPLAY + setup
            )
            page.goto(origin + "/wand")
            # The paired page forbids dynamic evaluation of a string predicate.
            page.locator('#wall-engine[data-engine="chatgpt"]').wait_for(state="attached", timeout=5000)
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
        pcm = pcm_path.read_bytes()
        _verify_rtp_turn(page, pcm, choice, 2800, calls, handoffs, errors, tap=True)
        page.close()
        # Recreated WebView can reach page boot before Android releases capture.
        # Fail both acquisition attempts, then exercise the isolated audio clock.
        page = open_wall(recover=True)
        page.wait_for_function(
            "() => fake.mics===1 && document.getElementById('eva-voice-status').textContent.includes('luistert op dit scherm')",
            timeout=8500,
        )
        assert page.evaluate("fake.transientErrors===2")
        print("Recovered microphone after renderer restart", flush=True)
        _verify_rtp_turn(page, pcm, choice, 300, calls, handoffs, errors, tap=True)
        page.close()
        cold = True
        page = open_wall()
        page.wait_for_timeout(500)
        assert page.evaluate("fake.mics") == 0
        _verify_rtp_turn(page, pcm, choice, 2400, calls, handoffs, errors, tap=True, cold=True)
        page.close()
        tapping = cold = False
        served.clear()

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
        assert len(pcm) % 2 == 0 and 16000 <= len(pcm) <= 160000
        # Exercise both a ready peer while the question is ongoing, and a delayed
        # session.started that must not trigger speculative STT before signaling ends.
        for delay in (0, 1600):
            if delay:
                page = open_wall()
                page.wait_for_function(
                    "() => document.getElementById('eva-voice-status').textContent.includes('luistert op dit scherm')",
                    timeout=7000,
                )
            _verify_rtp_turn(page, pcm, choice, delay, calls, handoffs, errors)
            if not delay:
                # Force disposal while subsequent turns are in flight. A stale
                # opening track must not take down the wake or live source.
                devtools = page.context.new_cdp_session(page)
                for _ in range(4):
                    devtools.send("HeapProfiler.collectGarbage")
                    page.evaluate("fake.play(null)")
                    page.wait_for_timeout(650)
                    assert page.evaluate("fake.rtc.readyState==='open' && fake.original.readyState==='live'")
                    assert sum(x > 300 for x in _envelope(base64.b64decode(page.evaluate("fake.drain()")), 480)) >= 70
                    page.evaluate("fake.reply()")
                    page.wait_for_timeout(1100)
                devtools.detach()
                print("Verified four additional turns across garbage collection", flush=True)
                _verify_farewell(page, pcm, calls, errors)
            page.close()
            calls.clear()
            handoffs.clear()


def _verify_farewell(page, pcm, calls, errors):
    """The last transcript may precede the last audible WebRTC packet by seconds."""
    page.evaluate("""() => {
        const say=(type,role,transcript)=>fake.rtc.send(JSON.stringify({type,turn:{role,transcript}}));
        say('turn.created','user'); say('turn.done','user','Ik weet genoeg, ik ga koken.');
        say('turn.created','assistant'); say('turn.done','assistant','Eet smakelijk!');
        fake.reply(); fake.replyLoop = setInterval(fake.reply,600);
    }""")
    page.wait_for_timeout(5600)
    assert page.evaluate("fake.original.readyState==='live' && fake.rtc.readyState==='open'")
    page.evaluate("clearInterval(fake.replyLoop)")
    page.wait_for_function(
        "() => fake.original.readyState==='ended' && fake.rtc.readyState==='closed'", timeout=9500
    )
    page.wait_for_timeout(1250)
    page.evaluate("b=>fake.play(b)", base64.b64encode(pcm).decode("ascii"))
    page.wait_for_function("fake.offers===2", timeout=5800)
    assert page.evaluate("fake.mics===1") and calls == ["handoff", "handoff"] and not errors
    print("Farewell protected playback, closed the uplink and rearmed local wake", flush=True)


def _verify_rtp_turn(page, pcm, choice, delay, calls, handoffs, errors, *, tap=False, cold=False):
    page.evaluate(
        """async ({pcm, delay, tap, cold}) => {
            fake.delay = delay;
            fake.receiveOpening = fake.capture;
            if (tap) {
                const button = document.getElementById('eva-orb-btn');
                button.dispatchEvent(new PointerEvent('pointerdown', {isPrimary:true, button:0}));
                if (cold) {
                    button.click();
                    await fake.play(pcm);
                } else {
                    const playing = fake.play(pcm);
                    await new Promise(resolve => setTimeout(resolve, 120));
                    button.click();
                    if (delay === 2800) {
                        // Model a busy WebView during negotiation. The microphone
                        // must keep its own clock even while rendering is blocked.
                        const end = performance.now() + 550;
                        while (performance.now() < end) {}
                    }
                    await playing;
                }
            } else await fake.play(pcm);
        }""",
        {"pcm": base64.b64encode(pcm).decode("ascii"), "delay": delay, "tap": tap, "cold": cold},
    )
    page.wait_for_function(
        "() => fake.swaps.length === 2 && fake.original.enabled && fake.drain",
        timeout=9000,
    )
    assert page.evaluate("fake.offerChoice") == ["/internal/v1/appliance/living/realtime/core/webrtc", *choice]
    # Wait until the remote side has the final consonants, including WebRTC jitter.
    page.wait_for_timeout(450)
    opening = base64.b64decode(page.evaluate("fake.drain()"), validate=True)
    if not cold:
        assert page.evaluate("!!fake.wakeClock && fake.wakeClock.state==='running'"), "Wake clock stopped"
        assert page.evaluate("fake.openingClock!==fake.wakeClock"), "Shared opening caused WebView crashes"
    assert page.evaluate("fake.openingClock.state==='closed'"), "Opening clock still active"
    sent = base64.b64decode(page.evaluate("btoa(fake.sent.join(''))"), validate=True)
    print("Source, capture and replay rates", page.evaluate("fake.graph"), flush=True)
    sender_fit = _opening_fit(pcm, sent)
    assert sender_fit >= 0.9, ("Opening lost before RTP", sender_fit)
    print("Sender fit", round(sender_fit, 3), "peer delay", delay, flush=True)
    print("Decoded audio", page.evaluate("fake.peerStats()"), flush=True)
    fit = _opening_fit(pcm, opening, peer=True)
    assert fit >= 0.9, ("Opening lost or duplicated over RTP", fit)
    assert calls == ([] if tap else ["handoff"]) and not errors, (calls, errors)
    if tap:
        # Even loud microphone input and silence must not initiate identification.
        # Have the remote peer acknowledge the actual phrase over the data channel.
        assert page.evaluate("!fake.probes?.length")
        page.evaluate("""() => {
            const say=(type, transcript)=>fake.rtc.send(JSON.stringify({type,turn:{role:'user',transcript}}));
            say('turn.created');
            say('turn.done', 'Hé Eva, hoe laat is het?');
        }""")
        page.wait_for_function("() => fake.probes?.length === 1", timeout=2500)
        assert page.evaluate("fake.probes.length === 1 && fake.probes.every(p => p.monitor_only && p.client_id === fake.offerClient)")
    else:
        assert handoffs[0]["client_id"] == page.evaluate("fake.offerClient")
    # The fixture peer answers only after receiving the complete question.
    audio = page.evaluate("""async () => {
        const heard = monitorReply();
        fake.reply();
        return await heard;
    }""")
    # A different second sound must cross the original live track without another offer.
    page.evaluate("fake.play(null)")
    # Let the receiver drain after simulated main-thread contention. No extra
    # input is generated. Check duration as well as the first live packet.
    page.wait_for_timeout(1350)
    live = base64.b64decode(page.evaluate("fake.drain()"), validate=True)
    active = [i for i, x in enumerate(_envelope(live, 480)) if x > 300]
    assert len(active) >= 80, ("Restored live microphone was silent or incomplete", len(active))
    print("Live signal arrival and duration (ms)", active[0]*10, len(active)*10, flush=True)
    result = page.evaluate("""() => ({
        wakeMs:fake.wakeMs, firstUplinkMs:fake.firstUplinkMs, prompts:fake.prompts, swaps:fake.swaps,
        offers:fake.offers, mics:fake.mics, sameTrack:fake.original.readyState==='live'
    })""")
    assert calls == ([] if tap else ["handoff"]) and not errors, (calls, errors)
    assert result["swaps"] == [
        {"restored": False, "muted": True},
        {"restored": True, "muted": True},
    ], result
    assert result["sameTrack"] and result["prompts"] == [], result
    assert result["offers"] == result["mics"] == 1, result
    assert (result["firstUplinkMs"] < len(pcm) / 32) == (delay < 1000), result
    print(
        f"UniFi {'tap' if tap else 'local wake'} and uninterrupted RTP, peer delay {delay} ms",
        result,
        "envelope fit",
        round(fit, 3),
        "reply",
        audio,
        flush=True,
    )
