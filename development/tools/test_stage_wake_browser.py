"""Rehearse the rendered stage wake functions with a real isolated AudioWorklet."""

from __future__ import annotations

import json
import os
from pathlib import Path
import runpy

# Playwright is installed only by the dedicated Chromium fixture job.
from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "src/eva/adapters/api"
ASSETS = API / "dashboard_static"
URL = "http://127.0.0.1:8765"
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
  let realWorklets = 0;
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
  if (realWorklets !== 1) throw Error('The rendered stage did not open the actual AudioWorklet.');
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


def main() -> None:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ.get("EVA_FIXTURE_CHROMIUM"),
            args=["--autoplay-policy=no-user-gesture-required"],
        )
        with browser:
            page = browser.new_page()

            def local(route):
                url = route.request.url
                if url == URL + "/":
                    route.fulfill(status=200, content_type="text/html", body=HTML)
                elif url == URL + "/internal/v1/appliance/static/eva-voice.js":
                    route.fulfill(status=200, content_type="application/javascript", path=ASSETS / "eva-voice.js")
                elif url == URL + "/internal/v1/appliance/static/vad-worklet.js":
                    route.fulfill(status=200, content_type="application/javascript", path=ASSETS / "vad-worklet.js")
                else:
                    route.abort()

            page.route("**/*", local)
            page.goto(URL)
            receipt = page.evaluate(SETUP, STAGE[START:END])
    print("Isolated stage capture:", json.dumps(receipt), flush=True)
    assert receipt["prompt"] == "testzin blijft intact" and receipt["ended"]
    assert len(receipt["calls"]) == 1
    call = receipt["calls"][0]
    assert call["rate"] == 16000 and 16000 <= call["samples"] <= 20500
    assert 5500 <= call["loudSamples"] <= 8000


if __name__ == "__main__":
    main()
