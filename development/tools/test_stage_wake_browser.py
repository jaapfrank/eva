"""Rehearse the rendered stage wake functions with a real isolated AudioWorklet."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
from threading import Thread

# Playwright is installed only by the dedicated Chromium fixture job.
from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "src/eva/adapters/api"
ASSETS = API / "dashboard_static"
STAGE = runpy.run_path(str(API / "immersive_stage_html.py"))["IMMERSIVE_STAGE_HTML"]
START = STAGE.index("    function releaseStageWakeGraph(")
END = STAGE.index("    async function toggleWakeSentinel(", START)
HTML = '<script src="/internal/v1/appliance/static/eva-voice.js"></script>'

SETUP = r"""
async (source) => {
  const window = globalThis;
  const navigator = globalThis.navigator;
  const producer = new AudioContext({sampleRate:44100});
  const capture = producer.createMediaStreamDestination();
  await producer.resume();
  const receiver = new AudioContext({sampleRate:44100});
  await receiver.resume();
  const originalWorklet = window.AudioWorkletNode;
  let realWorklets = 0, workletError = null;
  const addModule = receiver.audioWorklet.addModule.bind(receiver.audioWorklet);
  receiver.audioWorklet.addModule = async url => {
    try { return await addModule(url); } catch (error) {
      workletError = error.name + ': ' + error.message; throw error;
    }
  };
  window.AudioWorkletNode = class extends originalWorklet {
    constructor(...args) { super(...args); realWorklets++; }
  };
  Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {
    value: async () => capture.stream
  });
  const calls = [];
  let receive;
  const completed = new Promise(resolve => { receive = resolve; });
  let wakeSentinelEnabled = true, liveCallSession = null, wakeSentinelActiveObj = null;
  let wakeTriggerLock = false, wakeRoomHearing = false, ttsSpeaking = false, waveUntil = 0;
  const ensureAudioCtx = () => receiver;
  const syncWakeSentinelUi = () => {};
  const playWakeChime = () => {};
  const evaClientId = 'isolated-stage';
  const toggleRealtimeLiveCall = async ({initialUserPrompt}) => receive(initialUserPrompt);
  const fetch = async (path, opts) => {
    if (!path.endsWith('/wake-check')) throw Error('Unexpected fixture request.');
    const data = JSON.parse(opts.body);
    const binary = atob(data.audio_pcm_b64);
    const pcm = new Int16Array(Uint8Array.from(binary, c => c.charCodeAt(0)).buffer);
    const loudSamples = pcm.reduce((count, sample) => count + (Math.abs(sample) > 400 ? 1 : 0), 0);
    calls.push({rate: data.src_sample_rate, samples: pcm.length, loudSamples});
    return new Response(JSON.stringify({detected: true, remainder_nl: 'testzin blijft intact'}));
  };
  if (!globalThis.createEvaWakeSentinel) throw Error('Shared capture script unavailable.');
  const arm = eval(source + '\narmWakeSentinelCapture');
  await arm();
  if (realWorklets !== 1) throw Error('Expected the actual AudioWorklet; ' + (workletError || 'module not constructed'));
  const tone = producer.createOscillator(), gain = producer.createGain();
  tone.frequency.value = 440;
  gain.gain.value = 0;
  tone.connect(gain); gain.connect(capture); tone.start();
  const begin = producer.currentTime + 0.45;
  gain.gain.setValueAtTime(0.20, begin);
  gain.gain.setValueAtTime(0, begin + 0.45);
  const prompt = await Promise.race([
    completed, new Promise((_, reject) => setTimeout(() => reject(Error('No wake receipt.')), 5000))
  ]);
  const ended = capture.stream.getAudioTracks()[0].readyState === 'ended';
  await producer.close();
  await receiver.close();
  return {calls, realWorklets, prompt, ended};
}
"""


class FixtureServer(BaseHTTPRequestHandler):
    def log_message(self, *_args: str) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        paths = {
            "/internal/v1/appliance/static/eva-voice.js": "eva-voice.js",
            "/internal/v1/appliance/static/vad-worklet.js": "vad-worklet.js",
        }
        if self.path == "/":
            data = HTML.encode()
            kind = "text/html; charset=utf-8"
        elif self.path in paths:
            data = (ASSETS / paths[self.path]).read_bytes()
            kind = "application/javascript"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    # Browser AudioWorklet module fetch is not always intercepted by page.route.
    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureServer) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                with pw.chromium.launch(
                    executable_path=os.environ.get("EVA_FIXTURE_CHROMIUM"),
                    args=["--autoplay-policy=no-user-gesture-required"],
                ) as browser:
                    page = browser.new_page()
                    page.goto(f"http://127.0.0.1:{server.server_port}/")
                    receipt = page.evaluate(SETUP, STAGE[START:END])
        finally:
            server.shutdown()
    print("Isolated stage capture:", json.dumps(receipt), flush=True)
    assert receipt["prompt"] == "testzin blijft intact" and receipt["ended"]
    assert len(receipt["calls"]) == 1
    call = receipt["calls"][0]
    assert call["rate"] == 16000 and 16000 <= call["samples"] <= 20500
    assert 5500 <= call["loudSamples"] <= 8000


if __name__ == "__main__":
    main()
