const src = require('node:fs').readFileSync(require('node:path').resolve(
  __dirname, '../../../src/eva/adapters/api/dashboard_static/eva-wall-overlay.js'), 'utf8');
const camera = src.slice(src.indexOf('function openLocalCamera('), src.indexOf('  var imgEl = null;'));
require('node:test').test('direct camera, receipt, cancellation and relay fallback', async () => {
  const script = camera + '\n(' + checks.toString() + ')()';
  await require('node:vm').runInNewContext(script, {require, AbortController, setImmediate});
});

async function checks() {
  const assert = require('node:assert/strict');
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const timers = new Map();
  globalThis.setTimeout = (fn, ms) => {
    const id = Symbol();
    timers.set(id, { fn, ms });
    return id;
  };
  globalThis.clearTimeout = id => timers.delete(id);
  function deadline() {
    assert.equal(timers.size, 1);
    const [{ fn, ms }] = timers.values();
    assert.equal(ms, 5000);
    return fn;
  }

  let peer, request, respond;
  const candidates = [{ candidate: 'first', sdpMid: '0' }, { candidate: 'second', sdpMLineIndex: 0 }];
  const success = { ok: true, json: async () => ({ answer: 'remote', candidates }) };
  globalThis.fetch = (url, options) => {
    request = { url, ...options };
    return respond(options.signal);
  };
  globalThis.RTCPeerConnection = class {
    constructor(config) {
      peer = this;
      this.config = config;
      this.calls = [];
      this.closed = 0;
    }
    addTransceiver(...args) { this.calls.push(args); }
    async createOffer() { return { type: 'offer', sdp: 'original' }; }
    async setLocalDescription(offer) {
      this.calls.push(offer.sdp);
      this.localDescription = { ...offer, sdp: 'with ICE' };
    }
    async setRemoteDescription(answer) { this.calls.push(answer); }
    async addIceCandidate(candidate) { this.calls.push(candidate); }
    close() { this.closed++; }
  };
  globalThis.MediaStream = class {
    constructor(tracks) { this.tracks = tracks; }
  };

  function start(reply = async () => success) {
    assert.equal(timers.size, 0);
    respond = reply;
    request = null;
    const events = [];
    const track = { kind: 'video', stops: 0, stop() { this.stops++; } };
    const video = {
      play: async () => {},
      requestVideoFrameCallback(fn) { this.pending = fn; return 0; },
      cancelVideoFrameCallback(id) { this.cancelled = id; this.pending = null; }
    };
    const stop = openLocalCamera(video, 'wall-1', () => events.push('playing'), () => events.push('failure'));
    assert.equal(typeof stop, 'function');
    assert.deepEqual([video.muted, video.autoplay, video.playsInline], [true, true, true]);
    function check(expected) {
      stop();
      stop();
      assert.deepEqual(events, expected);
      assert.equal(peer.closed, 1);
      assert.equal(video.srcObject, null);
      assert.equal(timers.size, 0);
      if (request) assert.equal(request.signal.aborted, true);
    }
    return { video, track, events, stop, check };
  }

  async function test() {
    const live = start();
    await flush();
    assert.deepEqual(peer.config, { iceServers: [] });
    assert.deepEqual(peer.calls, [
      ['video', { direction: 'recvonly' }], 'original', { type: 'answer', sdp: 'remote' }, ...candidates
    ]);
    assert.equal(request.url, '/internal/v1/appliance/wall-dashboard/camera-offer');
    assert.equal(request.method, 'POST');
    assert.equal(request.credentials, 'same-origin');
    assert.equal(request.headers['Content-Type'], 'application/json');
    assert.deepEqual(JSON.parse(request.body), { offer: 'original', overlay_id: 'wall-1' });
    const receive = peer.ontrack;
    const stream = new MediaStream([live.track]);
    receive({ track: live.track, streams: [stream] });
    assert.equal(live.video.srcObject, stream);
    assert.deepEqual(live.events, []);
    live.video.pending();
    live.video.pending();
    assert.deepEqual(live.events, ['playing']);
    const lateFrame = live.video.pending, lateEnd = live.track.onended, lateTimer = deadline();
    live.stop();
    lateFrame(); lateEnd(); lateTimer(); receive({ track: live.track });
    assert.equal(live.track.stops, 1);
    assert.equal(live.video.cancelled, 0);
    live.check(['playing']);

    const fallback = start();
    await flush();
    delete fallback.video.requestVideoFrameCallback;
    peer.ontrack({ track: fallback.track, streams: [] });
    assert.deepEqual(fallback.video.srcObject.tracks, [fallback.track]);
    fallback.video.videoWidth = 640;
    fallback.video.videoHeight = 0;
    fallback.video.onplaying();
    fallback.video.ontimeupdate();
    assert.deepEqual(fallback.events, []);
    fallback.video.videoHeight = 480;
    fallback.video.onplaying();
    fallback.video.ontimeupdate();
    const end = fallback.track.onended;
    end(); end();
    fallback.check(['playing', 'failure']);

    const blank = start();
    await flush();
    peer.ontrack({ track: blank.track });
    const delayed = blank.video.pending;
    deadline()();
    delayed();
    blank.check(['failure']);

    const frozen = start();
    await flush();
    peer.ontrack({ track: frozen.track });
    frozen.video.pending();
    deadline()();
    frozen.check(['playing', 'failure']);

    const lost = start();
    await flush();
    peer.iceConnectionState = 'disconnected';
    peer.oniceconnectionstatechange();
    lost.check(['failure']);

    for (const reply of [async () => ({ ok: false }), async () => ({ ok: true, json: async () => ({}) }),
      async () => { throw new Error('offline'); }]) {
      const failed = start(reply);
      await flush();
      failed.check(['failure']);
    }

    let aborted = false;
    const fetching = start(signal => new Promise((resolve, reject) => {
      signal.addEventListener('abort', () => { aborted = true; reject(new Error('aborted')); });
    }));
    await flush();
    assert.equal(request.signal.aborted, false);
    fetching.stop();
    assert.equal(aborted, true);
    await flush();
    assert.equal(peer.calls.length, 2);
    fetching.check([]);

    const early = start();
    early.stop();
    await flush();
    assert.equal(request, null);
    early.check([]);
  }
  await test();
}
