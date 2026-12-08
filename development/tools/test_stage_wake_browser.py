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
async ({source, stressed}) => {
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
  let busyMs = 0, busyAudioStart = null, busyAudioEnd = null, markerAt = null;
  let checkedAt = null, responseAt = null, openedAt = null;
  const completed = new Promise(resolve => { receive = resolve; });
  let wakeSentinelEnabled = true, liveCallSession = null, wakeSentinelActiveObj = null;
  let wakeTriggerLock = false, wakeRoomHearing = false, ttsSpeaking = false, waveUntil = 0;
  const ensureAudioCtx = () => receiver;
  const syncWakeSentinelUi = () => {};
  const playWakeChime = () => {};
  const evaClientId = 'isolated-stage';
  const toggleRealtimeLiveCall = async ({initialUserPrompt}) => {
    openedAt = performance.now();
    receive(initialUserPrompt);
  };
  // The actual bounded LAN route reaches this synthetic endpoint BEFORE the
  // detector's wake response. Do not treat this as local-only capture.
  const fetch = async (path, opts) => {
    checkedAt = performance.now();
    if (!path.endsWith('/wake-check')) throw Error('Unexpected fixture request.');
    const data = JSON.parse(opts.body);
    const binary = atob(data.audio_pcm_b64);
    const pcm = new Int16Array(Uint8Array.from(binary, c => c.charCodeAt(0)).buffer);
    const loudSamples = pcm.reduce((count, sample) => count + (Math.abs(sample) > 400 ? 1 : 0), 0);
    let markerFrames = 0, bodyFrames = 0, firstMarker = -1, firstBody = -1;
    const power = (offset, frequency) => {
      let real = 0, imag = 0;
      for (let i = 0; i < 320; i++) {
        const angle = 2 * Math.PI * i * frequency / 16000;
        real += pcm[offset + i] * Math.cos(angle);
        imag += pcm[offset + i] * Math.sin(angle);
      }
      return Math.hypot(real, imag) / 160;
    };
    if (stressed) {
      for (let at = 0; at + 320 <= pcm.length; at += 320) {
        const lead = power(at, 500), marker = power(at, 1000), body = power(at, 1500);
        if (marker > 1000 && marker > lead * 2 && marker > body * 2) {
          if (firstMarker < 0) firstMarker = at;
          markerFrames++;
        }
        if (body > 1000 && body > lead * 2 && body > marker * 2) {
          if (firstBody < 0) firstBody = at;
          bodyFrames++;
        }
      }
    }
    calls.push({rate: data.src_sample_rate, samples: pcm.length, loudSamples,
                markerFrames, bodyFrames, firstMarker, firstBody});
    if (stressed) await new Promise(resolve => setTimeout(resolve, 350));
    responseAt = performance.now();
    return new Response(JSON.stringify({detected: true, remainder_nl: 'testzin blijft intact'}));
  };
  if (!globalThis.createEvaWakeSentinel) throw Error('Shared capture script unavailable.');
  const arm = eval(source + '\narmWakeSentinelCapture');
  await arm();
  if (realWorklets !== 1) throw Error('Expected the actual AudioWorklet; ' + (workletError || 'module not constructed'));
  const tone = producer.createOscillator(), gain = producer.createGain();
  tone.frequency.value = stressed ? 500 : 440;
  gain.gain.value = 0;
  tone.connect(gain); gain.connect(capture); tone.start();
  const begin = producer.currentTime + 0.45;
  gain.gain.setValueAtTime(0.20, begin);
  gain.gain.setValueAtTime(0, begin + (stressed ? 0.64 : 0.45));
  if (stressed) {
    // No gap between wake-like lead, command-start marker and the command body.
    markerAt = begin + 0.24;
    tone.frequency.setValueAtTime(1000, markerAt);
    tone.frequency.setValueAtTime(1500, begin + 0.34);
    setTimeout(() => {
      busyAudioStart = producer.currentTime;
      const t = performance.now();
      while (performance.now() - t < 250) { /* busy kiosk event loop */ }
      busyMs = performance.now() - t;
      busyAudioEnd = producer.currentTime;
    }, Math.max(0, (begin + 0.18 - producer.currentTime) * 1000));
  }
  const prompt = await Promise.race([
    completed, new Promise((_, reject) => setTimeout(() => reject(Error('No wake receipt.')), 5000))
  ]);
  const ended = capture.stream.getAudioTracks()[0].readyState === 'ended';
  await producer.close();
  await receiver.close();
  return {calls, realWorklets, prompt, ended, busyMs, busyAudioStart, busyAudioEnd,
          markerAt, checkedAt, responseAt, openedAt};
}
"""


def _stage_code(begin: str, end: str) -> str:
    start = STAGE.index(begin)
    return STAGE[start:STAGE.index(end, start)]


POCKET_DROP_CODE = (
    _stage_code("    function syncLiveCallUi(", "    window.addEventListener('online'")
    + _stage_code("    function admitPocketVoiceUi(", "    async function toggleRealtimeLiveCall(")
    + _stage_code("    function startHybridContinuousVoiceSession(", "    async function startOpenAiOrCodexWebrtcSession(")
)

POCKET_DROP = r"""
async ({source, verified, via}) => {
  document.body.innerHTML = '<button id="btn-mic"></button><button id="btn-live-call"></button>'
    + '<span id="live-call-label"></span><input id="talk-input" /><span id="eva-subtitle"></span>'
    + '<span id="hud-speaker-pill" hidden></span><audio id="rt-remote-audio"></audio>';
  const $ = id => document.getElementById(id);
  const local = new AudioContext();
  const stream = local.createMediaStreamDestination().stream;
  const [track] = stream.getTracks();
  const sess = {stream, transport:'webrtc', connected:true, sessionId:'fixture-private'};
  let liveCallSession = sess;
  let userIntendedLiveCall = true, liveReconnectAttempts = 0, liveReconnectTimer = null, idleSleepWatchdog = null;
  let ttsSpeaking = false, waveUntil = 0, sharedVoiceWire = null, sharedVoiceWireFailed = false, sharedVoiceWireRetryAfter = 0;
  let recognitionStarts = 0, posted = [], scheduled = [];
  const isPocketMode = true, wakeSentinelEnabled = true, stage = {};
  const syncWakeSentinelUi = () => {}, touchConversationActivity = () => {};
  const setTimeout = (_callback, delay) => scheduled.push(delay);
  const fetch = (path) => { posted.push(path); return Promise.resolve(new Response('{}')); };
  window.createEvaLocalSpeechRecognition = () => ({start() { recognitionStarts++; }});
  const actions = eval(source + '\n({admitPocketVoiceUi, scheduleLiveCallReconnect, startHybridContinuousVoiceSession})');
  const admitted = actions.admitPocketVoiceUi(sess, {data:{private_pocket:verified}});
  if (via === 'reconnect') actions.scheduleLiveCallReconnect();
  else actions.startHybridContinuousVoiceSession(sess, 'test connection lost');
  const result = {
    admitted, open: Boolean(liveCallSession), track: track.readyState,
    recognitionStarts, posted, scheduled,
    privatePillHidden: $('hud-speaker-pill').hidden, status: $('eva-subtitle').textContent,
  };
  track.stop();
  await local.close();
  return result;
}
"""


def verify_pocket_drop(browser, address: str) -> None:
    receipts = []
    for verified, via in ((True, "reconnect"), (True, "hybrid"), (False, "hybrid"), (False, "reconnect")):
        page = browser.new_page()
        page.goto(address)
        receipt = page.evaluate(POCKET_DROP, {"source": POCKET_DROP_CODE, "verified": verified, "via": via})
        print("Pocket connection drop:", json.dumps({"verified": verified, "via": via, **receipt}), flush=True)
        receipts.append((verified, via, receipt))
        page.close()
    for verified, via, receipt in receipts:
        if verified:
            assert receipt["admitted"] and not receipt["open"] and receipt["track"] == "ended", receipt
            assert receipt["recognitionStarts"] == 0 and not receipt["scheduled"], receipt
            assert receipt["posted"] == ["/internal/v1/appliance/living/realtime/stop"], receipt
            assert receipt["privatePillHidden"] and "Privéverbinding" in receipt["status"], receipt
        elif via == "hybrid":
            assert not receipt["admitted"] and receipt["open"] and receipt["track"] == "live", receipt
            assert receipt["recognitionStarts"] == 1 and not receipt["posted"], receipt
        else:
            assert not receipt["admitted"] and not receipt["open"] and receipt["track"] == "ended", receipt
            assert receipt["recognitionStarts"] == 0 and receipt["scheduled"] == [1500], receipt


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
                    address = f"http://127.0.0.1:{server.server_port}/"
                    verify_pocket_drop(browser, address)
                    if os.environ.get("EVA_FIXTURE_POCKET_DROP_ONLY") == "1":
                        return
                    for stressed in (False, True):
                        page = browser.new_page()
                        page.goto(address)
                        receipt = page.evaluate(SETUP, {"source": STAGE[START:END], "stressed": stressed})
                        validate(receipt, stressed)
                        page.close()
        finally:
            server.shutdown()

def validate(receipt: dict, stressed: bool) -> None:
    print("Stressed" if stressed else "Isolated", "stage capture:", json.dumps(receipt), flush=True)
    assert receipt["prompt"] == "testzin blijft intact" and receipt["ended"]
    assert len(receipt["calls"]) == 1
    call = receipt["calls"][0]
    assert call["rate"] == 16000
    assert receipt["checkedAt"] <= receipt["responseAt"] <= receipt["openedAt"]
    if stressed:
        assert receipt["busyMs"] >= 245
        assert receipt["busyAudioStart"] < receipt["markerAt"] < receipt["busyAudioEnd"]
        assert receipt["responseAt"] - receipt["checkedAt"] >= 340
        assert call["firstMarker"] > 0 and call["firstBody"] > call["firstMarker"]
        assert 4 <= call["markerFrames"] <= 6
        assert 13 <= call["bodyFrames"] <= 16
    else:
        assert 16000 <= call["samples"] <= 20500
        assert 5500 <= call["loudSamples"] <= 8000


if __name__ == "__main__":
    main()
