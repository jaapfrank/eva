"""Unified Wand + 3D Stage voice client, cross-frame bridge, and single-session server dedup."""

from __future__ import annotations

from pathlib import Path
import inspect
import json
from queue import SimpleQueue
import shutil
import subprocess
import tempfile
from typing import Any

import pytest

from eva.operations.appliance_realtime_voice import RealtimeVoiceHub
from eva.operations.appliance_setup import ApplianceSetupService


class _FakeProc:
    def __init__(self) -> None:
        self.pid = -1
        self.terminated = False
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        _ = timeout
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9


class _FakeBridgeLease:
    def __init__(self) -> None:
        self.activated_session: str | None = None
        self.revoked = False

    def activate(self, session_id: str, *, is_worker_alive: Any, lifetime_seconds: float) -> None:
        _ = (is_worker_alive, lifetime_seconds)
        self.activated_session = session_id

    def revoke(self) -> None:
        self.revoked = True


class _FakeWarmWorker:
    def __init__(self) -> None:
        self.proc = _FakeProc()
        self.temp_dir = tempfile.TemporaryDirectory(prefix="eva-test-rt-")
        self.bridge_lease = _FakeBridgeLease()


def test_realtime_hub_replaces_existing_session_for_same_client_id(tmp_path: Path) -> None:
    hub = RealtimeVoiceHub(tmp_path)
    try:
        w1 = _FakeWarmWorker()
        w2 = _FakeWarmWorker()
        w_pocket = _FakeWarmWorker()
        w3 = _FakeWarmWorker()

        hub._register_codex_session("sid_wall_1", w1, client_id="display_abc123")  # type: ignore[arg-type]
        assert list(hub._codex_sessions) == ["sid_wall_1"]
        assert w1.bridge_lease.activated_session == "sid_wall_1"
        assert not w1.bridge_lease.revoked

        # Switching between /wand and 3D Stage reuses the same display client_id -> old session retired!
        hub._register_codex_session("sid_stage_2", w2, client_id="display_abc123")  # type: ignore[arg-type]
        assert list(hub._codex_sessions) == ["sid_stage_2"]
        assert w1.bridge_lease.revoked is True
        assert w1.proc.terminated is True
        assert w2.bridge_lease.activated_session == "sid_stage_2"
        assert w2.bridge_lease.revoked is False

        # A distinct Pocket phone client can coexist alongside the wall screen (up to cap 2).
        hub._register_codex_session("sid_pocket_1", w_pocket, client_id="pocket_phone9")  # type: ignore[arg-type]
        assert set(hub._codex_sessions) == {"sid_stage_2", "sid_pocket_1"}
        assert w2.bridge_lease.revoked is False
        assert w_pocket.bridge_lease.revoked is False

        # A 3rd distinct client evicts the oldest session.
        hub._register_codex_session("sid_other_3", w3, client_id="display_other7")  # type: ignore[arg-type]
        assert set(hub._codex_sessions) == {"sid_pocket_1", "sid_other_3"}
        assert w2.bridge_lease.revoked is True
        assert w2.proc.terminated is True
        assert w_pocket.bridge_lease.revoked is False
    finally:
        hub.close_all()


def test_realtime_hub_empty_client_id_and_sanitization(tmp_path: Path) -> None:
    hub = RealtimeVoiceHub(tmp_path)
    try:
        assert hub._clean_client_id("  disp!lay@ 123/abc  ") == "display123abc"
        assert len(hub._clean_client_id("a" * 100)) == 64

        w1, w2 = _FakeWarmWorker(), _FakeWarmWorker()
        hub._register_codex_session("sid_anon_1", w1, client_id=None)  # type: ignore[arg-type]
        hub._register_codex_session("sid_anon_2", w2, client_id="")  # type: ignore[arg-type]
        # Empty/None client_id never falsely retires another anonymous session below cap 2.
        assert set(hub._codex_sessions) == {"sid_anon_1", "sid_anon_2"}
        assert not w1.bridge_lease.revoked
    finally:
        hub.close_all()


def test_negotiate_codex_oauth_webrtc_cold_start_respects_spawn_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = RealtimeVoiceHub(tmp_path)
    lease = tmp_path / "auth.json"
    lease.write_text(json.dumps({"access_token": "tok_test", "account_id": "acc_test"}), encoding="utf-8")

    spawn_sig = inspect.signature(hub._spawn_warm_codex_worker)
    spawn_calls: list[dict[str, Any]] = []

    class _FakeColdWorker(_FakeWarmWorker):
        def __init__(self) -> None:
            super().__init__()
            self.thread_id = "thr_cold_1"
            self.seq = 0
            self.inbox: SimpleQueue[dict[str, Any] | None] = SimpleQueue()

        def set_capturing(self, capturing: bool) -> None:
            _ = capturing

        def send_obj(self, payload: dict[str, Any]) -> None:
            if payload.get("method") == "thread/realtime/start":
                self.inbox.put({
                    "method": "thread/realtime/sdp",
                    "params": {"threadId": self.thread_id, "sdp": "v=0\r\ncold-answer\r\n"},
                })

        def wait_for_rpc_id(self, rpc_id: int, timeout_s: float = 8.0) -> dict[str, Any]:
            _ = (rpc_id, timeout_s)
            return {}

        def close(self) -> None:
            self.temp_dir.cleanup()

    def _fake_spawn(*args: Any, **kwargs: Any) -> _FakeColdWorker:
        # Enforce the exact real _spawn_warm_codex_worker signature!
        spawn_sig.bind(*args, **kwargs)
        spawn_calls.append(kwargs)
        return _FakeColdWorker()

    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", _fake_spawn)
    monkeypatch.setattr(hub, "warm_standby_async", lambda *a, **kw: None)
    try:
        res1 = hub._negotiate_codex_oauth_webrtc(
            offer_sdp="v=0\r\noffer1",
            requested_model="gpt-realtime-2.1",
            voice="juniper",
            instructions="Test",
            session_update_payload=None,
            codex_lease_path=lease,
            client_id="display_cold1",
        )
        res2 = hub._negotiate_codex_oauth_webrtc(
            offer_sdp="v=0\r\noffer2",
            requested_model="gpt-realtime-2.1",
            voice="juniper",
            instructions="Test",
            session_update_payload=None,
            codex_lease_path=lease,
            client_id="display_cold1",
        )
        assert res1["ok"] is True and res2["ok"] is True
        assert len(spawn_calls) == 2
        assert list(hub._codex_sessions) == [res2["session_id"]]
    finally:
        hub.close_all()


def test_start_realtime_webrtc_session_forwards_client_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "runtime",
        repo_root=tmp_path / "repo",
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
    )
    captured: dict[str, Any] = {}

    def _fake_negotiate(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "ok": True,
            "session_id": "rt_cdx_test123",
            "transport": "webrtc",
            "protocol": "codex_v3",
            "backend": "chatgpt_codex_webrtc",
            "model": kwargs["model"],
            "voice": kwargs["voice"],
            "answer_sdp": "v=0\r\n",
        }

    monkeypatch.setattr(service._realtime_hub, "negotiate_openai_or_codex_webrtc", _fake_negotiate)
    res = service.start_realtime_webrtc_session(
        {"offer_sdp": "v=0\r\n", "client_id": "display_shared01", "for_live_call": True}
    )
    assert res["ok"] is True
    assert captured["client_id"] == "display_shared01"


def test_eva_voice_js_shared_client_id_peer_bridge_and_webrtc_negotiation() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed to execute eva-voice.js behavioral checks")
    root = Path(__file__).resolve().parents[3]
    voice_js = (root / "src/eva/adapters/api/dashboard_static/eva-voice.js").read_text(encoding="utf-8")
    harness = r"""
    const assert = require('node:assert/strict');
    const vm = require('node:vm');

    const storageMap = new Map();
    const sharedStorage = {
      getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
      setItem: (k, v) => { storageMap.set(k, String(v)); }
    };

    function makeWindow(origin, parentWin) {
      const listeners = [];
      const posted = [];
      const docListeners = [];
      const win = {
        location: { origin },
        sessionStorage: sharedStorage,
        WebSocket: { OPEN: 1 },
        document: {
          addEventListener: (ev, cb) => { docListeners.push({ ev, cb }); },
          removeEventListener: (ev, cb) => {
            for (let i = docListeners.length - 1; i >= 0; i--) {
              if (docListeners[i].ev === ev && docListeners[i].cb === cb) docListeners.splice(i, 1);
            }
          }
        },
        _docListeners: docListeners,
        addEventListener: (ev, fn) => { if (ev === 'message') listeners.push(fn); },
        removeEventListener: (ev, fn) => {
          const idx = listeners.indexOf(fn);
          if (idx >= 0) listeners.splice(idx, 1);
        },
        postMessage: (data, targetOrigin) => {
          posted.push({ data, targetOrigin });
        },
        _dispatchMessage: (ev) => { listeners.slice().forEach((fn) => fn(ev)); },
        _posted: posted
      };
      win.window = win;
      win.parent = parentWin || win;
      return win;
    }

    const hostWin = makeWindow('https://eva.local:8766', null);
    const childWin = makeWindow('https://eva.local:8766', hostWin);
    const opaqueWin = makeWindow('null', hostWin);
    const fetchCalls = [];
    const beaconCalls = [];
    let beaconShouldSucceed = true;
    let fetchOverride = null;
    const makeFetch = () => async (url, init) => {
      if (fetchOverride) return fetchOverride(url, init);
      fetchCalls.push({ url, init });
      if (url.endsWith('/voice-check')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ match: { status: 'household_voice_candidate', display_name: 'TestLid', similarity_pct: 91 } })
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, session_id: 'rt_cdx_1', answer_sdp: 'v=0\r\n', protocol: 'codex_v3' })
      };
    };

    const runInWindow = (win) => {
      const ctx = {
        window: win,
        document: win.document,
        sessionStorage: sharedStorage,
        WebSocket: { OPEN: 1 },
        Blob: class FakeBlob { constructor(parts, opts) { this.parts = parts; this.opts = opts; } },
        MediaStream: class FakeMediaStream { constructor(tracks) { this._tracks = tracks; } getAudioTracks() { return this._tracks; } getTracks() { return this._tracks; } },
        navigator: { sendBeacon: (url, blob) => { beaconCalls.push({ url, blob }); return beaconShouldSucceed; } },
        fetch: makeFetch(),
        btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
        setTimeout, clearTimeout,
        console
      };
      vm.runInNewContext(VOICE_JS, ctx);
      return win;
    };

    runInWindow(hostWin);
    runInWindow(childWin);
    runInWindow(opaqueWin);

    // 1. Shared display client_id across /wand & 3D Stage; isolated pocket client_id
    const wandId = hostWin.getEvaVoiceClientId('display');
    const stageId = childWin.getEvaVoiceClientId('display');
    const pocketId = childWin.getEvaVoiceClientId('pocket');
    assert.equal(wandId, stageId);
    assert.ok(wandId.startsWith('display_'));
    assert.ok(pocketId.startsWith('pocket_'));
    assert.notEqual(wandId, pocketId);

    // 2. Cross-frame peer bridge: embedded click toggles parent; parent state mirrors to child; untrusted origins rejected
    let hostToggles = 0;
    let hostActive = true;
    const childStates = [];
    const iframeStub = { contentWindow: childWin };
    const hostBridge = hostWin.createEvaVoicePeerBridge({
      embedded: false,
      getIframe: () => iframeStub,
      getState: () => ({ active: hostActive, statusText: '🟢 Live', speakerText: '🎙️ Jaap (89%)', speakerTitle: '' }),
      onToggle: () => { hostToggles += 1; hostActive = !hostActive; hostBridge.pushState(); }
    });
    const childBridge = childWin.createEvaVoicePeerBridge({
      embedded: true,
      onState: (st) => { childStates.push(st); }
    });

    // Child posted initial query -> deliver to host -> deliver host state back to child
    assert.equal(hostWin._posted.length, 1);
    assert.equal(hostWin._posted[0].targetOrigin, 'https://eva.local:8766');
    assert.equal(hostWin._posted[0].data.type, 'query');
    hostWin._dispatchMessage({ origin: 'https://eva.local:8766', source: childWin, data: hostWin._posted[0].data });
    assert.equal(childWin._posted.length, 1);
    childWin._dispatchMessage({ origin: 'https://eva.local:8766', source: hostWin, data: childWin._posted[0].data });
    assert.equal(childStates.length, 1);
    assert.equal(childStates[0].active, true);
    assert.equal(childStates[0].speakerText, '🎙️ Jaap (89%)');

    // Untrusted origin, opaque 'null' origin, or wrong source must be ignored
    hostWin._dispatchMessage({ origin: 'https://evil.example', source: childWin, data: { channel: 'eva_voice_bridge_v1', type: 'toggle' } });
    hostWin._dispatchMessage({ origin: 'https://eva.local:8766', source: {}, data: { channel: 'eva_voice_bridge_v1', type: 'toggle' } });
    let opaqueReceived = 0;
    opaqueWin.createEvaVoicePeerBridge({ embedded: true, onState: () => { opaqueReceived += 1; } });
    opaqueWin._dispatchMessage({ origin: 'null', source: hostWin, data: { channel: 'eva_voice_bridge_v1', type: 'state', active: true } });
    assert.equal(hostToggles, 0);
    assert.equal(opaqueReceived, 0);

    // Embedded child requests toggle -> host toggles single session & pushes updated state
    childBridge.requestToggle();
    const toggleMsg = hostWin._posted[hostWin._posted.length - 1];
    assert.equal(toggleMsg.data.type, 'toggle');
    hostWin._dispatchMessage({ origin: 'https://eva.local:8766', source: childWin, data: toggleMsg.data });
    assert.equal(hostToggles, 1);
    childWin._dispatchMessage({ origin: 'https://eva.local:8766', source: hostWin, data: childWin._posted[childWin._posted.length - 1].data });
    assert.equal(childStates[childStates.length - 1].active, false);

    // 3. Shared WebRTC negotiation + stop + speaker note formatting
    const sentDc = [];
    const dc = { readyState: 'open', send: (m) => sentDc.push(JSON.parse(m)) };
    assert.equal(hostWin.evaSendSpeakerContextNote(dc, 'codex_v3', 'Hallo'), true);
    assert.equal(sentDc[0].type, 'session.context.append');
    assert.equal(hostWin.evaSendSpeakerContextNote(dc, 'openai_realtime', 'Hallo 2'), true);
    assert.equal(sentDc[1].type, 'conversation.item.create');

    // Uniform 1.0 volume across TTS and WebRTC, plus Web Audio loudness boost for active WebRTC streams
    const dummyAudio = { volume: 0.2, muted: false };
    hostWin.applyEvaSpeechVolume(dummyAudio, 'tts');
    assert.equal(dummyAudio.volume, 1.0);
    dummyAudio.volume = 0.2;
    hostWin.applyEvaSpeechVolume(dummyAudio, 'webrtc');
    assert.equal(dummyAudio.volume, 1.0);

    // WebRTC stream routes through GainNode(2.35) + DynamicsCompressor -> MediaStreamDestination assigned to audioEl.srcObject,
    // keeping audioEl.muted=false & audioEl.volume=1.0 authoritative (zero double-playback, native mute works cleanly).
    let gainVal = 0, compConnected = false, disconnected = 0, destStopped = 0, sinkCreated = 0, sinkPaused = 0;
    const docListeners = hostWin._docListeners;
    hostWin.document.createElement = () => {
      sinkCreated++;
      return { muted: false, autoplay: false, playsInline: false, srcObject: null, play: () => Promise.resolve(), pause: () => { sinkPaused++; } };
    };
    let fakeCtxState = 'running', lastAc = null;
    const boostedOutStream = { id: 'boosted-out', getTracks: () => [{ stop: () => { destStopped++; } }], getAudioTracks: () => [{ id: 't-out' }] };
    hostWin.AudioContext = function FakeAC() {
      this.state = fakeCtxState;
      lastAc = this;
      this.destination = { id: 'dest' };
      this.resume = async () => { this.state = 'running'; };
      this.createMediaStreamSource = () => ({ connect: () => {}, disconnect: () => { disconnected++; } });
      this.createMediaStreamDestination = () => ({ stream: boostedOutStream });
      this.createGain = () => {
        const g = { gain: {}, connect: (n) => { if (n && n.isComp) compConnected = true; }, disconnect: () => { disconnected++; } };
        Object.defineProperty(g.gain, 'value', { set(v) { gainVal = v; }, get() { return gainVal; } });
        return g;
      };
      this.createDynamicsCompressor = () => ({
        isComp: true,
        threshold: { value: 0 }, knee: { value: 0 }, ratio: { value: 1 }, attack: { value: 0 }, release: { value: 0 },
        connect: () => {}, disconnect: () => { disconnected++; }
      });
    };
    const fakeStream = { id: 'raw-in', getAudioTracks: () => [{ addEventListener: () => {}, removeEventListener: () => {} }] };
    const rtAudio = { volume: 0.5, muted: false, srcObject: fakeStream, play: () => Promise.resolve() };
    hostWin.applyEvaSpeechVolume(rtAudio, 'webrtc');
    assert.equal(rtAudio.volume, 1.0);
    assert.equal(rtAudio.muted, false, 'audioEl stays unmuted so native mute/E2E monitor see live boosted audio');
    assert.equal(rtAudio.srcObject, boostedOutStream);
    assert.equal(sinkCreated, 1, 'hidden muted sink keeps raw WebRTC stream pumping in Chromium');
    assert.ok(gainVal > 2.0 && gainVal <= 2.5, 'expected ~2.35x WebRTC vocal boost');
    assert.equal(compConnected, true);

    // Late mute/unmute updates audioEl.muted directly (sole audible output -> zero doubling!)
    hostWin.setEvaSpeechMuted(rtAudio, true);
    assert.equal(rtAudio.muted, true);
    hostWin.setEvaSpeechMuted(rtAudio, false);
    assert.equal(rtAudio.muted, false);

    // Call teardown via 'off' disconnects Web Audio nodes, stops destination tracks, and pauses hidden sink
    hostWin.applyEvaSpeechVolume(rtAudio, 'off');
    assert.ok(disconnected >= 2, 'off must clean up boost nodes on call end');
    assert.equal(destStopped, 1);
    assert.equal(sinkPaused, 1);

    // Suspended AudioContext keeps rawStream on audioEl until resumed, and 'off' removes pointerdown unlock listener
    if (lastAc) lastAc.state = 'closed';
    fakeCtxState = 'suspended';
    const suspAudio = { volume: 0.5, muted: false, srcObject: fakeStream, play: () => Promise.resolve() };
    const origAc = hostWin.AudioContext;
    hostWin.AudioContext = function FakeSuspendedAC() {
      const ac = new origAc();
      ac.state = 'suspended';
      ac.resume = () => new Promise(() => {});
      return ac;
    };
    hostWin.applyEvaSpeechVolume(suspAudio, 'webrtc');
    assert.equal(suspAudio.muted, false);
    assert.equal(suspAudio.srcObject, fakeStream, 'must keep raw stream playable while AudioContext is suspended');
    assert.equal(docListeners.length, 1, 'suspended AudioContext should register pointerdown unlock');
    hostWin.applyEvaSpeechVolume(suspAudio, 'off');
    assert.equal(docListeners.length, 0, 'off must remove pending pointerdown unlock listener');

    const fakePc = {
      iceGatheringState: 'complete',
      localDescription: { sdp: 'v=0\r\nfake-offer' },
      createOffer: async () => ({ type: 'offer', sdp: 'v=0\r\nfake-offer' }),
      setLocalDescription: async () => {},
      addEventListener: () => {},
      removeEventListener: () => {}
    };
    (async () => {
      const neg = await hostWin.evaNegotiateWebrtcOffer(fakePc, {
        clientId: wandId,
        forLiveCall: true,
        model: 'gpt-realtime-2.1',
        voice: 'juniper'
      });
      assert.equal(neg.ok, true);
      assert.equal(fetchCalls[0].url, '/internal/v1/appliance/living/realtime/webrtc');
      assert.equal(fetchCalls[0].init.credentials, 'same-origin');
      const body = JSON.parse(fetchCalls[0].init.body);
      assert.equal(body.client_id, wandId);
      assert.equal(body.model, 'gpt-realtime-2.1');
      assert.equal(body.voice, 'juniper');

      // sendBeacon succeeds -> must NOT double-POST via fetch!
      beaconShouldSucceed = true;
      hostWin.evaStopRealtimeSession('rt_cdx_1', true);
      assert.equal(beaconCalls.length, 1);
      assert.equal(beaconCalls[0].url, '/internal/v1/appliance/living/realtime/stop');
      assert.equal(fetchCalls.length, 1);

      // sendBeacon fails -> falls back to fetch(keepalive: true)
      beaconShouldSucceed = false;
      hostWin.evaStopRealtimeSession('rt_cdx_2', true);
      assert.equal(fetchCalls.length, 2);
      assert.equal(fetchCalls[1].init.keepalive, true);
      assert.equal(fetchCalls[1].init.credentials, 'same-origin');

      // Normal stop (useBeacon=false) skips sendBeacon and honors caller fetchImpl
      beaconShouldSucceed = true;
      const customStops = [];
      hostWin.evaStopRealtimeSession('rt_cdx_3', false, (u) => { customStops.push(u); return Promise.resolve({}); });
      assert.equal(beaconCalls.length, 2);
      assert.deepEqual(customStops, ['/internal/v1/appliance/living/realtime/stop']);

      // Transient stale keep-alive network failure ("Failed to fetch") retries once cleanly
      let flakyAttempts = 0;
      fetchOverride = async (url, init) => {
        flakyAttempts += 1;
        if (flakyAttempts === 1) throw new TypeError('Failed to fetch');
        return { ok: true, status: 200, json: async () => ({ ok: true, session_id: 'rt_cdx_retry', answer_sdp: 'v=0\r\n' }) };
      };
      const retried = await hostWin.evaNegotiateWebrtcOffer(fakePc, { clientId: wandId, forLiveCall: true });
      assert.equal(retried.ok, true);
      assert.equal(flakyAttempts, 2);

      // Aborted signal must NOT retry on AbortError
      let abortAttempts = 0;
      fetchOverride = async () => {
        abortAttempts += 1;
        const e = new Error('Aborted'); e.name = 'AbortError'; throw e;
      };
      let sawAbort = false;
      try {
        await hostWin.evaNegotiateWebrtcOffer(fakePc, { clientId: wandId, signal: { aborted: false } });
      } catch (e) { sawAbort = e && e.name === 'AbortError'; }
      assert.equal(sawAbort, true);
      assert.equal(abortAttempts, 1);
      fetchOverride = null;

      // 4. Shared speaker monitor: borrowed ctx stays open, cloned track stops, getPendingPromise tracks flush
      let borrowedClosed = false;
      let clonedStopped = false;
      let procNode = null;
      const borrowedCtx = {
        sampleRate: 16000,
        destination: {},
        createMediaStreamSource: () => ({ connect: () => {}, disconnect: () => {} }),
        createScriptProcessor: () => { procNode = { connect: () => {}, disconnect: () => {}, onaudioprocess: null }; return procNode; },
        createGain: () => ({ gain: { value: 0 }, connect: () => {}, disconnect: () => {} }),
        close: () => { borrowedClosed = true; }
      };
      hostWin.AudioContext = function FakeAC() { return borrowedCtx; };
      const fakeStream = {
        getAudioTracks: () => [{
          clone: () => ({ stop: () => { clonedStopped = true; } })
        }]
      };
      const matches = [];
      const pcmFrames = [];
      let consumerActive = false;
      const mon = hostWin.createEvaLiveSpeakerMonitor(fakeStream, {
        ctx: borrowedCtx,
        cloneTrack: true,
        clientId: wandId,
        hasPcmConsumer: () => consumerActive,
        onPcm16Chunk: (f) => pcmFrames.push(f.length),
        onMatch: (m) => matches.push(m)
      });
      const loudBuf = new Float32Array(8000);
      for (let i = 0; i < loudBuf.length; i++) loudBuf[i] = 0.25 * Math.sin(i * 0.1);
      procNode.onaudioprocess({ inputBuffer: { getChannelData: () => loudBuf } });
      assert.equal(pcmFrames.length, 0); // hasPcmConsumer=false skipped PCM callback
      consumerActive = true;
      procNode.onaudioprocess({ inputBuffer: { getChannelData: () => new Float32Array(320) } });
      assert.equal(pcmFrames.length, 1);
      assert.equal(pcmFrames[0], 320);
      const pending = mon.flush(true);
      assert.ok(pending);
      assert.equal(mon.getPendingPromise(), pending);
      await pending;
      assert.equal(matches.length, 1);
      assert.equal(matches[0].display_name, 'TestLid');

      // Server `no_speech` response (ambient cough/coffee machine) must NOT fire onMatch or onCheckError,
      // and raises the adaptive noise floor so steady noise at the same level stops re-triggering.
      let checkErrors = 0;
      const monNoSpeech = hostWin.createEvaLiveSpeakerMonitor(fakeStream, {
        ctx: borrowedCtx,
        cloneTrack: false,
        clientId: wandId,
        minIntervalMs: 0,
        onMatch: (m) => matches.push(m),
        onCheckError: () => { checkErrors += 1; }
      });
      fetchOverride = async () => ({
        ok: true,
        status: 200,
        json: async () => ({ match: { status: 'no_speech', reason: 'silero_vad_no_speech' } })
      });
      const humBuf = new Float32Array(8000);
      for (let i = 0; i < humBuf.length; i++) humBuf[i] = 0.05 * Math.sin(i * 0.12);
      procNode.onaudioprocess({ inputBuffer: { getChannelData: () => humBuf } });
      const pNoSpeech = monNoSpeech.flush(true);
      assert.ok(pNoSpeech);
      await pNoSpeech;
      assert.equal(matches.length, 1, 'no_speech must not clobber active speaker via onMatch');
      assert.equal(checkErrors, 0, 'no_speech must not trigger onCheckError');

      // Same-level hum after no_speech adaptation must no longer qualify as active speech
      procNode.onaudioprocess({ inputBuffer: { getChannelData: () => humBuf } });
      assert.equal(monNoSpeech.flush(true), null, 'adapted suppress floor must suppress repeated steady hum');

      // Loud cough/clap no_speech must NOT latch the threshold above normal speech (capped at 0.055)
      const clapBuf = new Float32Array(8000);
      for (let i = 0; i < clapBuf.length; i++) clapBuf[i] = 0.45 * Math.sin(i * 0.12);
      procNode.onaudioprocess({ inputBuffer: { getChannelData: () => clapBuf } });
      const pClap = monNoSpeech.flush(true);
      assert.ok(pClap);
      await pClap;

      // Normal conversational stranger speech (~0.10 amp, gateRms ~0.065 > 0.055 cap) STILL fires unknown_voice immediately!
      fetchOverride = async () => ({
        ok: true,
        status: 200,
        json: async () => ({ match: { status: 'unknown_voice' } })
      });
      const strangerBuf = new Float32Array(8000);
      for (let i = 0; i < strangerBuf.length; i++) strangerBuf[i] = 0.10 * Math.sin(i * 0.12);
      procNode.onaudioprocess({ inputBuffer: { getChannelData: () => strangerBuf } });
      const pStranger = monNoSpeech.flush(true);
      assert.ok(pStranger);
      await pStranger;
      assert.equal(matches.length, 2);
      assert.equal(matches[1].status, 'unknown_voice');
      fetchOverride = null;
      monNoSpeech.stop();

      mon.stop();
      assert.equal(clonedStopped, true);
      assert.equal(borrowedClosed, false);
    })().catch((err) => { console.error(err); process.exitCode = 1; });
    """
    script = f"const VOICE_JS = {voice_js!r};\n" + harness
    subprocess.run([node, "-"], input=script, encoding="utf-8", check=True, timeout=15)


def test_wand_and_3d_stage_both_wire_unified_voice_client_and_bridge() -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML
    from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML

    for html in (WALL_DASHBOARD_HTML, IMMERSIVE_STAGE_HTML):
        assert "getEvaVoiceClientId(" in html
        assert "createEvaVoicePeerBridge(" in html
        assert "createEvaLiveSpeakerMonitor" in html
        assert "evaNegotiateWebrtcOffer(" in html
        assert "evaStopRealtimeSession" in html
        assert "evaSendSpeakerContextNote" in html
        assert "pagehide" in html
    assert "eva_wall_client_id" not in WALL_DASHBOARD_HTML
    assert "eva_stage_client_id" not in IMMERSIVE_STAGE_HTML
    assert "const bioProc = ctx.createScriptProcessor" not in IMMERSIVE_STAGE_HTML
