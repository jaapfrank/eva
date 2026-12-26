const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const assets = path.resolve(__dirname, '../../../src/eva/adapters/api/dashboard_static');
const worklet = fs.readFileSync(path.join(assets, 'vad-worklet.js'), 'utf8');
const sentinel = fs.readFileSync(path.join(assets, 'eva-voice.js'), 'utf8');

function newWorklet(sampleRate, onFrame) {
  let Processor;
  vm.runInNewContext(worklet, {
    sampleRate,
    AudioWorkletProcessor: class { constructor() { this.port = {postMessage: onFrame}; } },
    registerProcessor: (name, ctor) => { Processor = ctor; }
  });
  return new Processor();
}

function synth(rate, seconds, value) {
  return Float32Array.from({length: Math.round(rate * seconds)},
    (_, i) => value * Math.sin(i * 2 * Math.PI * 440 / rate));
}

function streamAudio(proc, pcm, block = 128) {
  for (let i = 0; i < pcm.length; i += block) proc.process([[pcm.subarray(i, i + block)]]);
}

for (const rate of [16000, 44100, 48000]) {
  test('worklet emits exactly 50 complete 20 ms frames per second at ' + rate, () => {
    const frames = [];
    const proc = newWorklet(rate, frame => frames.push(frame));
    streamAudio(proc, synth(rate, 1, 0.1));
    assert.equal(frames.length, 50);
    assert.ok(frames.every(frame => frame.pcm16.length === 320 && frame.rms > 0.06));
  });
}

function graphNode() {
  return { connect() {}, gain: {}, frequency: {} };
}

async function newSentinel(rate, fallback = false, isPaused = () => false, window = {}) {
  const events = [];
  const ctx = {
    sampleRate: rate,
    createMediaStreamSource: graphNode, createBiquadFilter: graphNode, createGain: graphNode,
    createScriptProcessor: graphNode,
    audioWorklet: fallback ? null : { async addModule() {} },
  };
  vm.runInNewContext(sentinel, {
    window, AudioWorkletNode: class { constructor() { this.port = {}; } connect() {} },
    btoa: binary => Buffer.from(binary, 'binary').toString('base64'),
  });
  const nodes = await window.createEvaWakeSentinel({
    ctx, stream: {}, isPaused, dutch: () => true, onUtterance: (b64, sr) => events.push({pcm: Buffer.from(b64, 'base64'), sr}),
  });
  return {events, nodes};
}

for (const fallback of [false, true]) {
  test((fallback ? 'legacy' : 'worklet') + ' sentinel sends 16 kHz PCM and preserves the full voiced segment', async () => {
    const rate = 44100;
    const {events, nodes} = await newSentinel(rate, fallback);
    // 400 ms of lead-in, 400 ms of a voiced signal, then more than the 300 ms cutoff.
    const all = new Float32Array(rate * 2);
    all.set(synth(rate, 0.4, 0.15), Math.round(rate * 0.4));
    if (fallback) {
      for (let i = 0; i < all.length; i += 2048) {
        nodes.proc.onaudioprocess({ inputBuffer: { getChannelData: () => all.subarray(i, i+2048) } });
      }
    } else {
      const proc = newWorklet(rate, data => nodes.proc.port.onmessage({data}));
      streamAudio(proc, all);
    }
    assert.equal(events.length, 1);
    assert.equal(events[0].sr, 16000);
    // Exact 400ms pre-roll + 400ms speech + 300ms trailing silence.
    assert.equal(events[0].pcm.length, 17600 * 2);
    const waveform = events[0].pcm;
    const voicedSamples = Array.from({length: 6400}, (_, i) => waveform.readInt16LE((6400+i)*2));
    assert.ok(voicedSamples.filter(x => Math.abs(x) > 500).length > 5900);
  });
}

// Feed distinguishable synthetic PCM for each boundary; no microphone or live endpoint.
for (const fallback of [false, true]) {
  const mode = fallback ? 'legacy' : 'worklet';

  function feed(nodes, value, frames) {
    for (let i = 0; i < frames; i++) {
      if (fallback) {
        const input = new Float32Array(320).fill(value);
        nodes.proc.onaudioprocess({inputBuffer: {getChannelData: () => input}});
      } else {
        const pcm16 = new Int16Array(320).fill(Math.trunc(value * 32767));
        nodes.proc.port.onmessage({data: {pcm16, rms: Math.abs(value)}});
      }
    }
  }

  test(mode + ' clears stale pre-roll and incomplete speech on pause', async () => {
    let paused = false;
    const {events, nodes} = await newSentinel(16000, fallback, () => paused);
    feed(nodes, -0.007, 25);  // pre-pause ambient audio
    feed(nodes, -0.15, 11);   // interrupted speech, without an endpoint
    paused = true;
    feed(nodes, -0.08, 20);   // not eligible for any utterance
    assert.deepEqual(events, []);
    paused = false;
    feed(nodes, 0.006, 5);    // exactly 100 ms of new pre-roll
    feed(nodes, 0.15, 20);
    feed(nodes, 0, 15);
    assert.equal(events.length, 1);
    const {pcm} = events[0];
    assert.equal(pcm.length, (5 + 20 + 15) * 320 * 2);
    assert.ok(pcm.readInt16LE(0) > 0);
    for (let i = 0; i < pcm.length; i += 2) assert.ok(pcm.readInt16LE(i) >= 0);
  });

  test(mode + ' never adds the prior utterance lead-in to a second utterance', async () => {
    const {events, nodes} = await newSentinel(16000, fallback);
    feed(nodes, -0.007, 25);
    feed(nodes, 0.15, 20);
    feed(nodes, 0, 15);
    assert.equal(events.length, 1);
    assert.ok(events[0].pcm.readInt16LE(0) < 0);
    feed(nodes, 0.15, 20); // starts without new idle frames
    feed(nodes, 0, 15);
    assert.equal(events.length, 2);
    assert.equal(events[1].pcm.length, (20 + 15) * 320 * 2);
    assert.ok(events[1].pcm.readInt16LE(0) > 4000);
  });
}

test('legacy pause also discards a partial frame before resuming', async () => {
  let paused = false;
  const {events, nodes} = await newSentinel(16000, true, () => paused);
  const feed = (count, value) => nodes.proc.onaudioprocess({
    inputBuffer: {getChannelData: () => new Float32Array(count).fill(value)},
  });
  feed(160, -0.15);
  paused = true;
  feed(80, -0.15);
  paused = false;
  feed(6400, 0.15);
  feed(4800, 0);
  assert.equal(events.length, 1);
  assert.equal(events[0].pcm.length, 11200 * 2);
  assert.ok(events[0].pcm.readInt16LE(0) > 4000);
});

test('steady low-level noise does not request wake decoding', async () => {
  const rate = 48000;
  const {events, nodes} = await newSentinel(rate);
  const proc = newWorklet(rate, data => nodes.proc.port.onmessage({data}));
  streamAudio(proc, synth(rate, 15, 0.009));
  assert.deepEqual(events, []);
});

const { execFileSync } = require('node:child_process');
const stage = execFileSync('python3', ['-c',
  "import runpy,sys; print(runpy.run_path(sys.argv[1])['IMMERSIVE_STAGE_HTML'])",
  path.resolve(__dirname, '../../../src/eva/adapters/api/immersive_stage_html.py')], {encoding: 'utf8'});
const stageWakeStart = stage.indexOf('    function releaseStageWakeGraph(') >= 0 ? stage.indexOf('    function releaseStageWakeGraph(') : stage.indexOf('    async function pauseWakeSentinelCapture()');
const stageWakeEnd = stage.indexOf('    async function toggleWakeSentinel(', stageWakeStart);
assert.ok(stageWakeStart >= 0 && stageWakeEnd > stageWakeStart);

function stageWakeFixture({holdMic, holdGraph, wakeResult = { detected: true, remainder_nl: 'hallo' }} = {}) {
  const calls = [], prompts = [];
  let mic = 0, trackStops = 0, disconnects = 0, sharedOpens = 0, hooks = null;
  const stream = {getTracks: () => [{stop: () => { trackStops++; }}]};
  const node = () => ({disconnect: () => { disconnects++; }});
  const nodes = {src: node(), filter: node(), proc: {...node(), port: {onmessage() {}}}, zeroGain: node()};
  const sandbox = vm.createContext({
    wakeSentinelEnabled: true, liveCallSession: null, wakeSentinelActiveObj: null,
    wakeTriggerLock: false, wakeRoomHearing: false, ttsSpeaking: false, waveUntil: 0,
    navigator: {userAgent: 'EvaUnifiDisplay', mediaDevices: {
      getUserMedia: async () => { mic++; if (holdMic) await holdMic; return stream; }
    }},
    window: {createEvaWakeSentinel: async opts => { sharedOpens++; hooks = opts; if (holdGraph) await holdGraph; return nodes; }},
    ensureAudioCtx: () => ({state: 'running'}),
    syncWakeSentinelUi() {}, playWakeChime() {}, performance: {now: () => 1},
    toggleRealtimeLiveCall: async ({initialUserPrompt}) => { prompts.push(initialUserPrompt); },
    setTimeout: fn => { queueMicrotask(fn); return 1; }, clearTimeout() {},
    $: () => ({}), localStorage: {setItem() {}}, evaClientId: 'fixture',
    fetch: async (url, opts) => {
      calls.push({url, data: JSON.parse(opts.body)});
      return {ok: true, json: async () => wakeResult};
    }
  });
  vm.runInContext(stage.slice(stageWakeStart, stageWakeEnd), sandbox);
  return {sandbox, nodes, calls, prompts, get mic() { return mic; }, get trackStops() { return trackStops; },
    get sharedOpens() { return sharedOpens; }, get disconnects() { return disconnects; }, get hooks() { return hooks; }};
}

test('stage wake shares the wall capture, sends its actual PCM rate and preserves wake remainder', async () => {
  const f = stageWakeFixture();
  await f.sandbox.armWakeSentinelCapture();
  assert.equal(f.sharedOpens, 1);
  assert.equal(f.hooks.isPaused(), false);
  f.hooks.onSpeechState('speech');
  assert.equal(f.sandbox.wakeRoomHearing, true);
  await f.hooks.onUtterance('synthetic-pcm', 16000);
  assert.deepEqual(f.calls, [{url: '/internal/v1/appliance/living/wake-check',
    data: {audio_pcm_b64: 'synthetic-pcm', client_id: 'fixture', src_sample_rate: 16000}}]);
  assert.deepEqual(f.prompts, ['hallo']);
  assert.equal(f.trackStops, 1);
  assert.equal(f.disconnects, 4);
  assert.equal(f.nodes.proc.port.onmessage, null);
});

test('stage disable during mic acquisition releases late tracks and ignores duplicate arm', async () => {
  let release;
  const f = stageWakeFixture({holdMic: new Promise(r => { release = r; })});
  const a = f.sandbox.armWakeSentinelCapture();
  const b = f.sandbox.armWakeSentinelCapture();
  f.sandbox.wakeSentinelEnabled = false;
  await f.sandbox.pauseWakeSentinelCapture();
  release();
  await Promise.all([a, b]);
  assert.equal(f.mic, 1);
  assert.equal(f.trackStops, 1);
  assert.equal(f.sharedOpens, 0);
});

test('stage disable while AudioWorklet initializes disconnects late graph without wake calls', async () => {
  let release;
  const f = stageWakeFixture({holdGraph: new Promise(r => { release = r; })});
  const armed = f.sandbox.armWakeSentinelCapture();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.sharedOpens, 1);
  f.sandbox.wakeSentinelEnabled = false;
  await f.sandbox.pauseWakeSentinelCapture();
  release();
  await armed;
  assert.equal(f.trackStops, 1);
  assert.equal(f.disconnects, 4);
  assert.equal(f.nodes.proc.port.onmessage, null);
  assert.deepEqual(f.calls, []);
});

test('browser recognition requires genuine local support before it can ever be started', () => {
  function fromBrowser(SpeechRecognition) {
    const window = {SpeechRecognition};
    vm.runInNewContext(sentinel, {window});
    return window.createEvaLocalSpeechRecognition();
  }
  let started = 0;
  class LegacyRecognition { start() { started++; } }
  assert.equal(fromBrowser(LegacyRecognition), null);
  assert.equal(fromBrowser(class extends LegacyRecognition {
    get processLocally() { return false; }
    set processLocally(_requested) {}
  }), null);
  const local = fromBrowser(class extends LegacyRecognition { processLocally = false; });
  assert.equal(local.processLocally, true);
  assert.equal(started, 0);
  local.start();
  assert.equal(started, 1);
});

test('both stage and wall route automatic browser recognition through the local-only guard', () => {
  const wall = fs.readFileSync(path.resolve(__dirname,
    '../../../src/eva/adapters/api/wall_dashboard_html.py'), 'utf8');
  assert.match(wall, /startWallWebSpeechEngine\(\)[\s\S]*?createEvaLocalSpeechRecognition\?\.\(/);
  assert.equal(stage.split('window.createEvaLocalSpeechRecognition?.()').length - 1, 2);
  assert.doesNotMatch(wall + stage, /new SR\(/);
});

function wakeTail(fetch) {
  const window = {};
  vm.runInNewContext(sentinel, {
    window, fetch, setTimeout, clearTimeout,
    btoa: binary => Buffer.from(binary, 'binary').toString('base64'),
  });
  return window.createEvaWakeTail();
}

function pushFrames(cap, count, value) {
  for (let i=0; i<count; i++) cap.push(new Int16Array(320).fill(value), value/32768);
}

test('speech continues over readiness, with one local STT request and no duplicate uplink', async () => {
  const order = [];
  const cap = wakeTail(async (url, opts) => {
    order.push('stt');
    assert.equal(url, '/internal/v1/appliance/living/stt');
    const body = JSON.parse(opts.body);
    assert.equal(body.client_id, 'wall');
    const samples = Buffer.from(body.audio_pcm_b64, 'base64');
    assert.equal(samples.length, 35*640);
    assert.equal(samples.readInt16LE(0), 3000);
    assert.equal(samples.readInt16LE(19*640), 4400);
    return {ok:true, json:async () => ({transcript:'lamp aan'})};
  });
  pushFrames(cap, 10, 3000);
  const signal = new AbortController().signal;
  const text = cap.finish('wall', signal);
  pushFrames(cap, 10, 4400);
  pushFrames(cap, 14, 0);
  assert.deepEqual(order, []);
  pushFrames(cap, 1, 0);
  assert.equal(await text, 'lamp aan');
  await assert.rejects(cap.finish('wall', signal));
  assert.deepEqual(order, ['stt']);
});

test('quiet, cancellation, and overflow never submit a partial command', async () => {
  const cap = wakeTail(assert.fail);
  const signal = new AbortController().signal;
  assert.equal(await cap.finish('wall', signal), '');
  const stopped = wakeTail(assert.fail);
  pushFrames(stopped, 12, 3000);
  const pending = stopped.finish('wall', signal);
  stopped.abort();
  await assert.rejects(pending);
  const tooShort = wakeTail(assert.fail);
  pushFrames(tooShort, 4, 3100);
  pushFrames(tooShort, 15, 0);
  await assert.rejects(tooShort.finish('wall', signal));
  const long = wakeTail(assert.fail);
  pushFrames(long, 601, 3000);
  await assert.rejects(long.finish('wall', signal));
});

test('failed or late transcription cannot be treated as a successful handover', async () => {
  for (const kind of ['http','empty','cancelled']) {
    const controller = new AbortController();
    const cap = wakeTail(async () => {
      if (kind === 'cancelled') controller.abort();
      return {ok:kind !== 'http', json:async () => ({transcript: kind === 'empty' ? '' : 'lamp aan'})};
    });
    pushFrames(cap, 15, 3200);
    pushFrames(cap, 15, 0);
    await assert.rejects(cap.finish('wall', controller.signal));
  }
});

test('correction during local STT invalidates the first transcript before delivery', async () => {
  const submitted = [];
  let release;
  const cap = wakeTail(async (_, opts) => {
    submitted.push(Buffer.from(JSON.parse(opts.body).audio_pcm_b64, 'base64').length);
    if (submitted.length === 1) await new Promise(resolve => { release = resolve; });
    return {ok:true, json:async () => ({transcript:submitted.length===1 ? 'aan' : 'aan, nee uit'})};
  });
  pushFrames(cap, 15, 3500);
  pushFrames(cap, 15, 0);
  const pending = cap.finish('wall', new AbortController().signal);
  await new Promise(resolve => setImmediate(resolve));
  pushFrames(cap, 12, 3000);
  pushFrames(cap, 15, 0);
  release();
  assert.equal(await pending, 'aan, nee uit');
  assert.deepEqual(submitted, [30*640,57*640]);
});

test('140 ms of audible correction is transcribed, never treated as silence', async () => {
  const cap = wakeTail(async () => ({ok:true, json:async () => ({transcript:'nee'})}));
  pushFrames(cap, 7, 4900);
  pushFrames(cap, 15, 0);
  assert.equal(await cap.finish('wall', new AbortController().signal), 'nee');
});

test('paused wake verifier drops late positive checks and discards queued audio', async () => {
  let release, paused = false, calls = 0, triggered = 0;
  const window = {};
  vm.runInNewContext(sentinel, {
    window, AbortController, setTimeout, clearTimeout,
    fetch: async () => {
      calls++;
      await new Promise(resolve => { release = resolve; });
      return {ok:true, json:async () => ({detected:true})};
    }
  });
  const verifier = window.createEvaWakeVerifier({
    current: () => true, generation: () => 1, session: () => null,
    blocked: () => paused, idle() {}, trigger() { triggered++; },
  });
  verifier.onUtterance('first', 16000);
  verifier.onUtterance('pending', 16000);
  paused = true;
  assert.equal(verifier.isPaused(), true);
  paused = false;
  release();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls, 1);
  assert.equal(triggered, 0);
});

test('only current server approval can open a call, even on legacy displays', async () => {
  const window = {};
  let calls = 0, trigger = 0, generation = 1, hints = 0;
  vm.runInNewContext(sentinel, {
    window, AbortController, setTimeout, clearTimeout,
    fetch: async () => { calls++; return {ok:true, json:async () => ({detected:calls === 3})}; }
  });
  const verifier = window.createEvaWakeVerifier({
    current: () => true, generation: () => generation, session: () => null,
    blocked: () => false, idle() {}, trigger() { trigger++; }, candidate() { hints++; },
  });
  verifier.onUtterance('positive',16000,Promise.resolve(1));
  await new Promise(resolve => setImmediate(resolve));
  verifier.onUtterance('clear negative',16000,Promise.resolve(2));
  await new Promise(resolve => setImmediate(resolve));
  verifier.onUtterance('stale',16000,Promise.resolve(1));
  generation++;
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual([hints,calls,trigger], [0,3,0]);
});

test('2.3.0 never receives audio over the native bridge even during a mid-sentence pause', async () => {
  let submissions = 0;
  const legacy = {EvaDisplayNative: {submitWake() { submissions++; return 0; }, wakeResult() { return 0; }}};
  const {events, nodes} = await newSentinel(16000, true, () => false, legacy);
  for (const [seconds, level] of [[.5,.1],[.14,0],[1,.1],[.4,0]]) {
    nodes.proc.onaudioprocess({inputBuffer:{getChannelData: () => synth(16000,seconds,level)}});
  }
  assert.equal(submissions, 0);
  assert.equal(events.length, 1);
  assert.ok(events[0].pcm.length > 1.6*32000);
});

test('UniFi plays the original WebRTC stream without a second output audio clock', () => {
  let clocks = 0;
  const window = { EvaDisplayNative: {}, AudioContext: class { constructor() { clocks++; } } };
  vm.runInNewContext(sentinel, { window });
  const stream = {getAudioTracks: () => [{}]}, audio = {muted: true};
  window.prepareEvaSpeechAudio();
  window.applyEvaSpeechVolume(audio, 'webrtc', stream);
  assert.equal(audio.srcObject, stream);
  assert.equal(audio.muted, true);
  assert.equal(clocks, 0);
});

test('UniFi keeps a soft syllable and a 400 ms pause in the same opening', async () => {
  const {events,nodes} = await newSentinel(16000,true,() => false,{EvaDisplayNative:{}});
  const feed = (frames,value) => nodes.proc.onaudioprocess({
    inputBuffer:{getChannelData: () => new Float32Array(frames*320).fill(value)},
  });
  feed(20,.003); feed(16,.08); feed(9,.014); feed(20,0);
  assert.equal(events.length,0);
  feed(45,.07); feed(15,0);
  assert.equal(events.length,1);
  assert.equal(events[0].pcm.length,125*640);
  feed(20,.08); feed(24,0);
  assert.equal(events.length,2);
});

function openingAudio(hold = false) {
  const buffers = [], swaps = [], starts = [];
  let stopped = 0, release;
  const mic = {enabled:false}, tx = {stop() { stopped++; }};
  const sender = {async replaceTrack(track) { swaps.push(track); }};
  const dest = {stream:{getAudioTracks:()=>[tx],getTracks:()=>[tx]}};
  const ctx = {
    createMediaStreamDestination: () => dest,
    createBuffer(channels,n,rate) {
      assert.equal(channels,1); assert.equal(rate,16000);
      const data = new Float32Array(n);
      buffers.push(data);
      return {getChannelData: () => data};
    },
    createBufferSource() { return {
      connect(out) { assert.equal(out,dest); }, disconnect() {}, stop() {},
      start(at) { starts.push(at); release=()=>this.onended?.(); if (!hold) release(); },
    }; },
  };
  return {sender,mic,tx,ctx,buffers,swaps,starts,get stopped() {return stopped;},finish:()=>release()};
}

test('verified opening excludes pre-roll and uses the muted RTP sender exactly once', async () => {
  const io=openingAudio(), window={};
  const opts={ctx:{sampleRate:16000,createMediaStreamSource:graphNode,createBiquadFilter:graphNode,
    createGain:graphNode,createScriptProcessor:graphNode},stream:{}};
  const controller=new AbortController();
  let active=null, delivery;
  vm.runInNewContext(sentinel, {
    window, AbortController, setTimeout, clearTimeout, btoa:s=>Buffer.from(s,'binary').toString('base64'),
    fetch: async url => {
      assert.ok(url.endsWith('/wake-check'));
      return {ok:true,json:async()=>({detected:true,remainder_nl:'test'})};
    }
  });
  const verifier=window.createEvaWakeVerifier({
    current:()=>true, generation:()=>1, session:()=>active, blocked:()=>false, idle(){},
    trigger(_,cap){active={postWakeCap:cap};delivery=cap.forward(io.sender,io.mic,io.ctx,controller.signal);},
  });
  const nodes=await window.createEvaWakeSentinel({...opts,...verifier});
  for (const [n,v] of [[20,-.005],[25,.2],[15,0]]) {
    nodes.proc.onaudioprocess({inputBuffer:{getChannelData:()=>new Float32Array(320*n).fill(v)}});
  }
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(await delivery,true);
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  assert.equal(io.stopped,1);
  assert.equal(io.buffers.length,1);
  assert.equal(io.buffers[0].length,25*320);
  assert.ok(io.buffers[0].every(s=>s>0));
  await assert.rejects(active.postWakeCap.forward(io.sender,io.mic,io.ctx,controller.signal));
});

test('tap audio is cancelled without restoring a live microphone or sending another request', async () => {
  const io=openingAudio(true), cap=wakeTail(assert.fail), controller=new AbortController();
  pushFrames(cap,18,3600); pushFrames(cap,15,0);
  const delivery=cap.forward(io.sender,io.mic,io.ctx,controller.signal);
  await new Promise(resolve=>setImmediate(resolve));
  controller.abort();
  await assert.rejects(delivery);
  assert.deepEqual(io.swaps,[io.tx]);
  assert.equal(io.mic.enabled,false);
  assert.equal(io.stopped,1);
});

test('a late correction stays on the same sender and a silent opening sends nothing', async () => {
  const io=openingAudio(true), controller=new AbortController();
  assert.equal(await wakeTail(assert.fail).forward(io.sender,io.mic,io.ctx,controller.signal),false);
  assert.deepEqual(io.swaps,[]);
  const cap=wakeTail(assert.fail);
  pushFrames(cap,18,3600);pushFrames(cap,15,0);
  const delivery=cap.forward(io.sender,io.mic,io.ctx,controller.signal);
  await new Promise(resolve=>setImmediate(resolve));
  pushFrames(cap,10,4700);pushFrames(cap,15,0);
  io.finish();
  await new Promise(resolve=>setImmediate(resolve));
  io.finish();
  assert.equal(await delivery,true);
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  assert.deepEqual(io.buffers.map(b=>b.length),[18*320,10*320]);
});

for (const early of [true,false]) {
  test('UniFi ignores partial text and sends one complete question, early=' + early, async () => {
    const window={EvaDisplayNative:{}}, requests=[], frames=[];
    let active=null, calls=0;
    const signal=new AbortController().signal;
    vm.runInNewContext(sentinel, {
      window, AbortController, setTimeout, clearTimeout, btoa:s=>Buffer.from(s,'binary').toString('base64'),
      fetch: async (url,opts) => {
        const data=JSON.parse(opts.body);
        if (url.endsWith('/stt')) {
          const raw=Buffer.from(data.audio_pcm_b64,'base64');
          frames.push(...new Int16Array(raw.buffer,raw.byteOffset,raw.length/2));
          return {ok:true,json:async()=>({ok:true,transcript:'Hé Eva, hoe laat is het?'})};
        }
        requests.push(data.prefix);
        return {ok:true,json:async()=>({detected:early || !data.prefix,engine:'nl-gpu-confirmed',
          remainder_nl: data.prefix ? 'mei' : 'hoe laat is het?'})};
      },
    });
    const nodes=await window.createEvaWakeSentinel({
      ctx:{sampleRate:16000,createMediaStreamSource:graphNode,createBiquadFilter:graphNode,
        createGain:graphNode,createScriptProcessor:graphNode},stream:{},
      ...window.createEvaWakeVerifier({
        current:()=>true, generation:()=>1, session:()=>active, blocked:()=>false, idle(){},
        trigger(text,cap){calls++;active={postWakeCap:cap,text};cap.prepare('wall',signal,cap.prefix);},
      }),
    });
    const feed=(n,v)=>nodes.proc.onaudioprocess({inputBuffer:{getChannelData:()=>new Float32Array(320*n).fill(v)}});
    feed(20,0);feed(65,.1);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(requests.length,1);
    assert.equal(calls,Number(early));
    feed(40,.2);feed(20,0);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(calls,1);
    assert.deepEqual(requests,early ? [true] : [true,false]);
    assert.equal(active.text + await active.postWakeCap.finish('wall',signal),'hoe laat is het?');
    if (early) {
      assert.equal(frames.filter(x=>x>0).length,105*320);
      assert.equal(frames[0],3276);
      assert.equal(frames[65*320],6553);
    } else assert.equal(frames.length,0);
  });
}

test('empty wall STT forwards the accepted opening and correction only once', async () => {
  const io=openingAudio(), signal=new AbortController().signal;
  const cap=wakeTail(async()=>({ok:true,json:async()=>({ok:true,transcript:''})}));
  cap.prepend(Array.from({length:31},()=>new Int16Array(320).fill(2700)));
  cap.prepare('wall',signal,false);
  pushFrames(cap,13,3900);
  pushFrames(cap,15,0);
  assert.equal(await cap.finish('wall',signal,io),null);
  assert.equal(io.buffers.length,1);
  assert.equal(io.buffers[0].length,44*320);
  assert.ok(io.buffers[0][31*320] > io.buffers[0][0]);
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  await assert.rejects(cap.finish('wall',signal,io));
});

test('cancellation and rejected STT authorization cannot forward any audio', async () => {
  for (const cancelled of [true,false]) {
    const io=openingAudio(), ctrl=new AbortController();
    const cap=wakeTail(async()=>{
      if (cancelled) ctrl.abort();
      return {ok:cancelled,json:async()=>({ok:true,transcript:''})};
    });
    cap.prepare('wall',ctrl.signal,false);
    pushFrames(cap,20,3900);
    pushFrames(cap,15,0);
    await assert.rejects(cap.finish('wall',ctrl.signal,io));
    assert.deepEqual(io.swaps,[]);
  }
});

// The UniFi WebView uses ScriptProcessor at the hardware rate, not the worklet.
function displayFixture(rate = 48000, display = true) {
  const submitted = [], window = display ? {EvaDisplayNative:{}} : {};
  vm.runInNewContext(sentinel, {window, btoa: data => Buffer.from(data, 'binary').toString('base64')});
  const ctx = {sampleRate:rate, createMediaStreamSource:graphNode, createBiquadFilter:graphNode,
    createGain:graphNode, createScriptProcessor:graphNode};
  let paused = false;
  return window.createEvaWakeSentinel({
    ctx, stream:{}, legacyProcessor:true, isPaused: () => paused,
    onPrefix: () => submitted.push('prefix'),
    onUtterance: (b64, sr) => {
      assert.equal(sr, 16000);
      submitted.push(Buffer.from(b64, 'base64'));
    },
  }).then(({proc}) => ({
    submitted,
    pause(value) { paused = value; },
    feed(count, level) {
      const pcm = synth(rate, count / 50, level);
      for (let i=0; i<pcm.length; i+=2048)
        proc.onaudioprocess({inputBuffer:{getChannelData: () => pcm.subarray(i, i + 2048)}});
    }
  }));
}

for (const rate of [16000, 48000]) {
  test('quiet display passes two soft syllables with original pre-roll at ' + rate, async () => {
    const {feed, submitted} = await displayFixture(rate);
    feed(200,.001); feed(10,.014); feed(2,.003); feed(10,.013); feed(26,0);
    assert.equal(submitted.length,1);
    assert.equal(submitted[0].length,(20+22+24)*640);
    const samples = new Int16Array(submitted[0].buffer,submitted[0].byteOffset,submitted[0].length/2);
    assert.ok(Math.max(...samples.subarray(6400,9600)) > 320);
  });
}

test('steady fan, transient, isolated soft plateau and higher room floor do not reach verifier', async () => {
  const {feed, submitted} = await displayFixture();
  feed(200,.001); feed(1,.007); feed(1,.011); feed(280,.007); feed(60,0);
  feed(200,.001); feed(10,.014); feed(30,0);
  feed(200,.006); feed(12,.014); feed(5,.006); feed(12,.014); feed(25,0);
  assert.deepEqual(submitted,[]);
});

test('a pause separates soft syllables and ordinary browser wake keeps its threshold', async () => {
  for (const display of [true,false]) {
    const {feed,pause,submitted} = await displayFixture(48000,display);
    feed(200,.001); feed(10,.014);
    pause(display); feed(4,.003); pause(false);
    feed(12,.013); feed(26,0);
    assert.deepEqual(submitted,[]);
  }
});

test('wall excludes pre-roll from the pause between a slow name and the question', async () => {
  const {feed, submitted} = await displayFixture(16000);
  feed(80,0); feed(48,.09); feed(19,0); feed(35,.08); feed(25,0);
  const completed = submitted.filter(Buffer.isBuffer);
  assert.equal(completed.length,1);
  assert.equal(completed[0].length,(20+48+19+35+15)*640);
});

test('a slow prefix check never evicts the complete wake before the following question', async () => {
  const window={EvaDisplayNative:{}}, requests=[];
  let release, active;
  vm.runInNewContext(sentinel, {
    window, AbortController, setTimeout, clearTimeout,
    fetch: async (url, opts) => {
      const {audio_pcm_b64: clip} = JSON.parse(opts.body);
      requests.push(clip);
      if (clip==='prefix') await new Promise(resolve=>{release=resolve;});
      return {ok:true,json:async()=>({detected:clip==='wake'})};
    }
  });
  const verifier=window.createEvaWakeVerifier({
    current:()=>true, generation:()=>1, session:()=>active, blocked:()=>false, idle(){},
    trigger(_,cap){active={postWakeCap:cap};}
  });
  verifier.onPrefix('prefix',16000,[]);
  verifier.onUtterance('wake',16000,[]);
  verifier.onUtterance('question',16000,[]);
  release();
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(requests,['prefix','wake']);
  assert.ok(active);
});

test('wall keeps a 14 second first question intact through connection setup', async () => {
  const signal=new AbortController().signal;
  const calls=[];
  const cap=wakeTail(async (_,opts)=>{
    calls.push(Buffer.from(JSON.parse(opts.body).audio_pcm_b64,'base64').length);
    return {ok:true,json:async()=>({ok:true,transcript:'hele vraag'})};
  });
  cap.prepare('wall',signal,false);
  pushFrames(cap,100,3300);
  const result=cap.finish('wall',signal);
  pushFrames(cap,600,3300);pushFrames(cap,15,0);
  assert.equal(await result,'hele vraag');
  assert.deepEqual(calls,[(700+15)*640]);
});

test('a click during an already transmitted opening must not close a live session', async () => {
  const io=openingAudio(true), ctrl=new AbortController();
  const cap=wakeTail(async()=>({ok:true,json:async()=>({ok:true,transcript:''})}));
  cap.prepare('wall',ctrl.signal,false);
  pushFrames(cap,100,3300);pushFrames(cap,15,0);
  const pending=cap.finish('wall',ctrl.signal,io);
  await new Promise(resolve=>setImmediate(resolve));
  pushFrames(cap,3,2000);pushFrames(cap,18,0);
  io.finish();
  assert.equal(await pending,null);
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  assert.equal(io.buffers.length,1);
});

test('wall retains a soft correction that follows the wake and invalidates the first decode', async () => {
  const calls=[], signal=new AbortController().signal;
  const cap=wakeTail(async (_,opts)=>{
    calls.push(Buffer.from(JSON.parse(opts.body).audio_pcm_b64,'base64').length);
    return {ok:true,json:async()=>({ok:true,transcript:calls.length===1?'ja':'ja nee'})};
  });
  cap.prepare('wall',signal,false);
  pushFrames(cap,30,3300);pushFrames(cap,15,0);
  for(let i=0;i<15;i++)cap.push(new Int16Array(320).fill(270),0.008,0.003);
  pushFrames(cap,15,0);
  assert.equal(await cap.finish('wall',signal),'ja nee');
  assert.deepEqual(calls,[45*640,75*640]);
});

test('wall health contains no transcript, server addresses or raw RTC records', async () => {
  const window={};
  let now=0;
  vm.runInNewContext(sentinel, {window,Date:{now:()=>now}});
  const pc={connectionState:'connected',getStats:async()=>[
    {type:'inbound-rtp',kind:'audio',packetsReceived:40,packetsLost:3,jitter:.021,concealedSamples:400,ssrc:17},
    {type:'local-candidate',address:'private'},
  ]};
  const session={pc,ready:true,providerStarted:true,userBuf:'private',postWakeCap:{localWake:true}};
  const watch=window.evaWatchWallCall(session);
  session.postWakeCap=null;
  session.openingSent=true;
  session.sawUserTurn=true;
  session.earlyReply=false;
  now=4200;
  await watch.sample();
  const stats=watch.finish('channel');
  assert.equal(stats.duration_ms,4200);
  assert.equal(stats.local_wake,true);
  assert.equal(stats.opening_sent,true);
  assert.equal(stats.user_turn,true);
  assert.equal(stats.early_reply,false);
  assert.equal(stats.lost,3);
  assert.equal(stats.jitter_ms,21);
  assert.doesNotMatch(JSON.stringify(stats),/private|ssrc/);
});

test('display overflow waits for a pause and never submits a prefix or suffix', async () => {
  const cap=wakeTail(assert.fail), ctrl=new AbortController();
  cap.prepare('wall',ctrl.signal,false);
  pushFrames(cap,40,3300);
  let done=false;
  const result=cap.finish('wall',ctrl.signal).then(data=>{done=true;return data;});
  pushFrames(cap,1050,3300);pushFrames(cap,14,0);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(done,false);
  pushFrames(cap,1,0);
  assert.equal((await result).discarded,true);
});

test('a late stop during display overflow never releases the microphone', async () => {
  const cap=wakeTail(assert.fail), ctrl=new AbortController();
  cap.prepare('wall',ctrl.signal,false);
  pushFrames(cap,40,3300);
  const result=cap.finish('wall',ctrl.signal);
  pushFrames(cap,1050,3300);
  ctrl.abort();
  cap.abort();
  await assert.rejects(result);
});

// Wall firmware runs one WebView microphone. Exercise real PCM transfers (including
// detachment) with a controllable recognizer so scheduling is deterministic in CI.
async function wallDetector(sampleRate = 16000, clock = null) {
  const window = {EvaDisplayNative:{}};
  const track = {readyState:'live', enabled:true, muted:false};
  const stream = {active:true, getAudioTracks:()=>[track]};
  if (clock) {
    window.document = {hidden:false};
    window.pauseEvaWallAudio = () => { clock.events.push('pause'); graph.closeDetector(); };
    window.resumeEvaWallAudio = () => clock.events.push('resume');
    window.setInterval = fn => { clock.poll = fn; return 42; };
    window.clearInterval = id => { assert.equal(id, 42); clock.poll = null; };
  }
  const calls = [], queue = [], status = [], openings = [];
  let worker, session, generation = 1, accept = true, stopped = false;
  const signal = new AbortController();
  vm.runInNewContext(sentinel, {
    window, AbortController, setTimeout, clearTimeout, Int16Array,
    Date: clock ? {now:()=>clock.now} : Date,
    btoa: binary => Buffer.from(binary,'binary').toString('base64'),
    Worker: class {
      constructor(url) {
        assert.equal(url, '/internal/v1/appliance/static/eva-wake-local.js');
        worker = this;
      }
      postMessage(data, transfer) { queue.push(structuredClone(data,{transfer})); }
      terminate() { stopped = true; }
    },
    fetch: async (url, opts) => {
      const body = JSON.parse(opts.body);
      calls.push({url, body, bytes:Buffer.from(body.audio_pcm_b64,'base64'), signal:opts.signal});
      return {ok:true, json:async()=>({ok:true, transcript:'Hé Eva, hoe laat is het?'})};
    }
  });
  const verifier = window.createEvaWakeVerifier({
    current:()=>true, localDisplay:true, clientId:'display_fixture', generation:()=>generation,
    session:()=>session, blocked:()=>Boolean(clock?.busy), idle(){}, localStatus:s=>status.push(s),
    trigger(text, cap) {
      assert.equal(text, '');
      if (!accept) return;
      session = {postWakeCap:cap,connectAbort:signal};
      openings.push(cap);
      cap.prepare('display_fixture', signal.signal, cap.prefix);
    }
  });
  const ctx = {sampleRate,state:"running",createGain:graphNode,createMediaStreamSource:graphNode,
    createBiquadFilter:graphNode,createScriptProcessor:graphNode};
  const graph = await window.createEvaWakeSentinel({ctx, stream,legacyProcessor:true,...verifier});
  const block = pcm => graph.proc.onaudioprocess({inputBuffer:{getChannelData:()=>pcm}});
  return {
    calls,queue,status,openings,signal,block,ctx,headers:graph.wakeHeaders,track,window,
    ready() { worker.onmessage({data:{ready:true}}); },
    feed(count, level) {
      block(new Float32Array(count*320).fill(level));
    },
    async answer(detected) {
      const {id} = queue.shift();
      worker.onmessage({data:{id,detected}});
      await new Promise(resolve=>setImmediate(resolve));
    },
    refuse() { accept = false; },
    reset() { generation++; },
    close() { graph.closeDetector(); assert.ok(stopped); }
  };
}

test('local readiness needs a working detector, running clock and fresh microphone frame', async () => {
  const f = await wallDetector();
  const header = () => f.headers()['X-Eva-Wall-Wake'];
  f.ready();
  assert.equal(header(), undefined);
  f.feed(2, 0);
  assert.equal(header(), 'capture-default');
  f.ctx.sinkId = {type:'none'};
  assert.equal(header(), 'capture-silent');
  f.ctx.state = 'suspended';
  assert.equal(header(), undefined);
  f.ctx.state = 'running';
  f.close();
  assert.equal(header(), undefined);
  assert.equal(f.calls.length, 0);
});

async function watchedWall() {
  const clock = {now:1000, events:[]};
  const wall = await wallDetector(16000, clock);
  wall.ready();
  const tick = (count, frames = false) => {
    for (let i=0; i<count; i++) {
      clock.now += 2000;
      if (frames) wall.feed(1, 0);
      clock.poll?.();
    }
  };
  return {...wall, clock, tick};
}

test('wall rearms a stalled local graph once, never for quiet frames or a momentary delay', async () => {
  const f = await watchedWall();
  f.tick(20, true);
  f.tick(2);
  f.tick(1, true);
  assert.deepEqual(f.clock.events, []);
  f.tick(5);
  assert.deepEqual(f.clock.events, ['pause', 'resume']);
  assert.equal(f.clock.poll, null);
  assert.equal(f.calls.length, 0);
});

test('ended track invalidates readiness even when Web Audio still delivers zeros', async () => {
  const f = await watchedWall();
  f.tick(1, true);
  f.track.readyState = 'ended';
  assert.equal(f.headers()['X-Eva-Wall-Wake'], undefined);
  f.tick(4, true);
  assert.deepEqual(f.clock.events, ['pause', 'resume']);
  assert.equal(f.calls.length, 0);
});

test('wake recovery lets a previously running AudioContext resume before replacing it', async () => {
  const f = await watchedWall();
  f.ctx.resume = async () => { f.ctx.state = 'running'; };
  f.ctx.state = 'suspended';
  f.tick(8);
  assert.equal(f.ctx.state, 'suspended', 'first gesture is still required');
  f.ctx.state = 'running';
  f.tick(1, true);
  f.ctx.state = 'suspended';
  f.tick(1);
  assert.equal(f.ctx.state, 'running');
  f.tick(5, true);
  assert.deepEqual(f.clock.events, []);
  f.close();
  assert.equal(f.clock.poll, null);
});

test('a microphone tap and a pending local check both own capture through a stall', async () => {
  const f = await watchedWall();
  const handlers = {};
  f.window.addEventListener = () => {};
  f.window.bindEvaTap({addEventListener(key, fn) { handlers[key] = fn; }}, () => true);
  handlers.pointerdown({isPrimary:true, button:0});
  f.tick(8);
  handlers.pointercancel();
  assert.deepEqual(f.clock.events, []);
  f.feed(50, .1);
  f.tick(8);
  assert.deepEqual(f.clock.events, []);
  await f.answer(false);
  f.tick(5);
  assert.deepEqual(f.clock.events, ['pause', 'resume']);
  assert.equal(f.calls.length, 0);
});

test('wall never renews capture through mute, user pause, hidden page or an active call', async () => {
  const f = await watchedWall();
  f.tick(1, true);
  f.track.muted = true;
  assert.equal(f.headers()['X-Eva-Wall-Wake'], undefined);
  f.tick(10);
  f.track.muted = false;
  f.track.enabled = false;
  f.tick(10);
  f.track.enabled = true;
  f.clock.busy = true;
  f.tick(10);
  f.clock.busy = false;
  f.window.document.hidden = true;
  f.tick(10);
  f.window.document.hidden = false;
  f.tick(1, true);
  f.feed(50, .1);
  f.tick(10);
  await f.answer(true);
  assert.equal(f.openings.length, 1);
  f.track.readyState = 'ended';
  f.tick(10);
  assert.deepEqual(f.clock.events, []);
  f.signal.abort();
  f.close();
});

for (const rate of [16000, 44100, 48000]) {
  test('soft greeting stays local before the normal 80 ms lead at ' + rate, async t => {
    for (const phase of [0, 7, 19]) {
      const f = await wallDetector(rate), io = openingAudio();
      t.after(f.close);
      f.ready();
      const ms = n => Math.round(n * rate / 1000);
      const input = new Float32Array(Math.ceil(ms(2800) / 2048) * 2048);
      // A quiet onset below the gate, a louder name and a distinct 240 ms question.
      input.fill(.008, ms(1000 + phase), ms(1060 + phase));
      input.fill(.009, ms(1060 + phase), ms(1180 + phase));
      input.fill(.04, ms(1180 + phase), ms(2200));
      input.fill(.08, ms(2200), ms(2440));
      for (let i = 0; i < input.length; i += 2048) f.block(input.subarray(i, i + 2048));

      const {pcm, offset} = f.queue[0];
      assert.ok(offset > 0 && pcm.subarray(0, offset).includes(262), 'missing quiet onset');
      assert.equal(pcm[offset], 294);
      assert.equal(f.calls.length, 0);
      await f.answer(true);
      assert.deepEqual(f.calls.map(c => c.url.split('/').pop()), ['local-wake']);
      assert.deepEqual(f.calls[0].bytes, Buffer.from(pcm.slice(offset).buffer));
      assert.ok(await f.openings[0].forward(io.sender, io.mic, io.ctx, f.signal.signal));
      assert.equal(io.buffers.length, 1);
      const sent = Int16Array.from(io.buffers[0], x => x * 32768);
      assert.deepEqual(sent.slice(0, pcm.length - offset), pcm.subarray(offset));
      // Fractional 44.1 kHz boundaries can mix one sample at the .009/.04 transition.
      assert.ok(Math.abs(sent.filter(x => x === 1310).length - (1020 - phase) * 16) <= 1);
      assert.equal(sent.filter(x => x === 2621).length, 12 * 320);
      assert.equal(f.calls.length, 1);
    }
  });
}

for (const early of [true,false]) {
  test('local wall wake keeps all samples through loading, delayed inference and setup, early='+early, async () => {
    const f = await wallDetector();
    f.feed(50,0);
    f.feed(5,.12); // short click, then a short pause before the real greeting
    f.feed(10,0);
    f.feed(46,.10);
    assert.equal(f.queue.length,0);
    f.ready();
    assert.equal(f.queue.length,1);
    const {offset} = f.queue[0];
    assert.equal(f.queue[0].pcm[4*320],3276);
    f.feed(21,.20);
    assert.equal(f.calls.length,0);
    await f.answer(early);
    if (!early) {
      assert.equal(f.queue.length,1);
      assert.equal(f.queue[0].pcm.length,20560);
      assert.equal(f.calls.length,0);
      await f.answer(true);
    }
    assert.equal(f.openings.length,1);
    f.feed(28,.15);
    f.feed(20,0);
    assert.equal(await f.openings[0].finish('display_fixture',f.signal.signal),'hoe laat is het?');
    assert.deepEqual(f.calls.map(c=>c.url.split('/').pop()),['local-wake','stt']);
    assert.equal(f.calls[0].body.client_id,'display_fixture');
    const data=f.calls[1].bytes;
    assert.ok(data.subarray(0,f.calls[0].bytes.length).equals(f.calls[0].bytes));
    const samples=new Int16Array(data.buffer,data.byteOffset,data.length/2);
    assert.equal(offset,0);
    assert.equal(samples.filter(n=>n>0).length,95*320);
    assert.deepEqual([4,50,71].map(n=>samples[n*320]),[3276,6553,4915]);
    assert.deepEqual(f.status,['ready']);
    f.close();
  });
}

for (const mode of ['negative','stale','rejected','closed']) {
  test('no display audio leaves the device for a '+mode+' local check', async () => {
    const f=await wallDetector();
    f.ready();
    f.feed(50,0);
    f.feed(46,.09);
    if (mode==='stale') f.reset();
    if (mode==='rejected') f.refuse();
    if (mode==='closed') f.close();
    await f.answer(mode!=='negative');
    if (mode==='negative') {
      f.feed(30,.09);
      await f.answer(false);
      f.feed(30,0);
      assert.equal(f.queue.length,0);
    }
    assert.equal(f.calls.length,0);
    assert.equal(f.openings.length,0);
    if (mode!=='closed') f.close();
  });
}

test('local display streams once at peer readiness and keeps the end without posting a transcript', async () => {
  const f=await wallDetector(), io=openingAudio(true);
  f.ready();
  f.feed(50,0);
  f.feed(46,.10);
  await f.answer(true);
  assert.equal(f.openings.length,1);
  const cap=f.openings[0];
  assert.equal(cap.localWake,true);
  f.feed(14,.20);
  const flushed=()=>new Promise(resolve=>setImmediate(resolve));
  const result=cap.forward(io.sender,io.mic,io.ctx,f.signal.signal);
  await flushed();
  assert.equal(io.buffers.length,1,'must not wait for a pause before forwarding');
  assert.equal(io.buffers[0].length,(4+46+14)*320);
  assert.equal(io.buffers[0][4*320],3276/32768);
  assert.equal(io.buffers[0][50*320],6553/32768);
  f.feed(20,.15);
  f.feed(5,.002);
  f.feed(15,0);
  io.finish();
  await flushed();
  assert.equal(io.buffers[1].length,28*320);
  assert.equal(io.buffers[1][0],4915/32768);
  assert.equal(io.buffers[1][24*320],65/32768);
  f.feed(12,0);
  io.finish();
  assert.equal(await result,true);
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  assert.equal(io.stopped,1);
  assert.deepEqual(f.calls.map(c=>c.url.split('/').pop()),['local-wake']);
  f.close();
});

test('local wake suppresses speculative STT through a slow dial and rejects an overlong buffer', async () => {
  const f=await wallDetector(), io=openingAudio();
  f.ready();
  f.feed(50,0);
  f.feed(46,.10);
  f.feed(16,0);
  await f.answer(true);
  f.feed(12,.1);
  f.feed(16,0);
  assert.equal(f.calls.length,1);
  f.feed(1000,.10);
  f.feed(20,0);
  await assert.rejects(f.openings[0].forward(io.sender,io.mic,io.ctx,f.signal.signal), /incomplete/);
  assert.deepEqual(io.swaps,[]);
  assert.equal(io.buffers.length,0);
  assert.equal(f.calls.length,1);
  f.close();
});

// A question can be below the room-adaptive gate after a clearly audible name.
for (const duringReplay of [false,true]) {
  test('local opening preserves soft question below the gate, duringReplay='+duringReplay, async () => {
    const cap=wakeTail(assert.fail), io=openingAudio(true), signal=new AbortController().signal;
    cap.localWake=true;
    cap.prepend(Array.from({length:50},()=>new Int16Array(320).fill(3300)));
    cap.prepare('display_fixture',signal,true);
    const question=()=>{
      for(let i=0;i<38;i++) cap.push(new Int16Array(320).fill(185),.00565,.010);
      for(let i=0;i<16;i++) cap.push(new Int16Array(320),0,.010);
    };
    if(!duringReplay) question();
    const delivery=cap.forward(io.sender,io.mic,io.ctx,signal);
    await new Promise(resolve=>setImmediate(resolve));
    if(duringReplay) question();
    io.finish();
    await new Promise(resolve=>setImmediate(resolve));
    if(io.buffers.length===2) io.finish();
    assert.equal(await delivery,true);
    const sent=io.buffers.flatMap(b=>Array.from(b,v=>v*32768));
    assert.equal(sent.filter(v=>v===185).length,38*320);
    assert.deepEqual(io.swaps,[io.tx,io.mic]);
  });
}

async function streamLocalOpening(blocks) {
  const cap=wakeTail(assert.fail), io=openingAudio(true), signal=new AbortController().signal;
  io.ctx.currentTime=2;
  cap.localWake=true;
  cap.prepend(Array.from({length:50},()=>new Int16Array(320).fill(3300)));
  cap.prepare('display_fixture',signal,true);
  const delivery=cap.forward(io.sender,io.mic,io.ctx,signal);
  const flush=()=>new Promise(resolve=>setImmediate(resolve));
  await flush();
  for(const block of blocks) {
    if(io.swaps.length===2) break;
    for(const level of block) cap.push(new Int16Array(320).fill(level),level/32768,.010);
    io.finish();
    await flush();
  }
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  assert.equal(await delivery,true);
  assert.equal(io.stopped,1);
  assert.equal(io.starts[0],2.12);
  assert.ok(io.starts.slice(1).every(at=>at===0));
  return io.buffers;
}

test('entire soft question spans three replays and ends below the room gate', async () => {
  const begin=Array(56).fill(185), middle=Array.from({length:56},(_,i)=>i%8<3?102:240);
  const end=Array(38).fill(195);
  const buffers=await streamLocalOpening([begin,middle,end.concat(Array(18).fill(0)),[]]);
  const sent=buffers.flatMap(b=>Array.from({length:b.length/320},(_,i)=>b[i*320]*32768));
  assert.deepEqual(sent,Array(50).fill(3300).concat(begin,middle,end,Array(8).fill(0)));
});

for(const level of [185,600]) {
  test('steady room sound yields the live microphone, level='+level, async () => {
    const buffers=await streamLocalOpening(Array(5).fill(Array(56).fill(level)));
    assert.ok(buffers.length<=3);
  });
}

test('an unbroken variable signal cannot hold the opening past its total budget', async () => {
  const blocks=Array(25).fill(Array.from({length:56},(_,i)=>i%7===0?215:710));
  const buffers=await streamLocalOpening(blocks);
  assert.ok(buffers.length>3);
  assert.ok(buffers.length<25);
});

test('UniFi tap retains soft pointer-down audio once and continues over RTP without STT',async()=>{
  const io=openingAudio(true), signal=new AbortController().signal, seen=[], requests=[];
  const cap=wakeTail((url)=>{requests.push(url);throw Error('no speculative STT');});
  pushFrames(cap,6,180);
  cap.prepare('wall',signal,false,{tap:true,monitor:{feed(pcm,rms){seen.push([pcm[0],rms]);}}});
  assert.equal(seen.length,6);
  assert.deepEqual(seen[0],[180,180/32768]);
  assert.ok(!cap.localWake);
  const delivery=cap.forward(io.sender,io.mic,io.ctx,signal);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(io.buffers[0][0],180/32768);
  pushFrames(cap,20,3100);
  pushFrames(cap,15,0);
  io.finish();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(io.buffers[1][0],3100/32768);
  io.finish();
  assert.equal(await delivery,true);
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  assert.equal(seen.length,6);
  const next=wakeTail((url)=>{requests.push(url);throw Error('no speculative STT');});
  next.prepare('wall',signal,false,{tap:true});
  pushFrames(next,10,2900);
  pushFrames(next,15,0);
  next.abort();
  await assert.rejects(next.forward(io.sender,io.mic,io.ctx,signal));
  const idle=wakeTail(assert.fail);
  idle.prepare('wall',signal,false,{tap:true});
  pushFrames(idle,40,0);
  assert.equal(await idle.forward(io.sender,io.mic,io.ctx,signal),false);
  assert.deepEqual(io.swaps,[io.tx,io.mic]);
  assert.deepEqual(requests,[]);
});

test('audible WebRTC tail delays farewell, silent packets do not',async()=>{
  const window={};
  let now=0, energy=.1;
  vm.runInNewContext(sentinel, {window,Date:{now:()=>now}});
  const session={pause:'close',pc:{getStats:async()=>[
    {type:'inbound-rtp',kind:'audio',totalAudioEnergy:energy}
  ]}};
  const watch=window.evaWatchWallCall(session);
  now=500;await watch.sample();
  energy+=.2;now=1000;await watch.sample();
  assert.equal(session.lastPlaybackMs,1000);
  now=1500;await watch.sample();
  assert.equal(session.lastPlaybackMs,1000);
  assert.doesNotMatch(JSON.stringify(watch.finish('idle')),/nergy|layback/);
});

function coldCapture() {
  let load, reject, node;
  const window={}, captured=[], fed=[];
  class AudioWorkletNode {
    constructor(){this.port={};node=this;}
    connect(){}
    disconnect(){this.detached=true;}
  }
  vm.runInNewContext(fs.readFileSync(path.join(assets,'eva-wall-live.js'),'utf8'),{window,AudioWorkletNode});
  const ctx={sampleRate:48000,currentTime:.05,
    audioWorklet:{addModule:()=>new Promise((yes,no)=>{load=yes;reject=no;})}};
  const original=e=>captured.push(e.inputBuffer.getChannelData(0)[0]);
  const legacy={onaudioprocess:original,connect(){},disconnect(){}};
  const stop=window.evaColdTapCapture(ctx,{connect(){},disconnect(){}},{},legacy,pcm=>fed.push(pcm[0]));
  return {ctx,legacy,original,load,reject,stop,captured,fed,
    node:()=>node,
    script:x=>legacy.onaudioprocess?.({inputBuffer:{getChannelData:()=>[x]}}),
    frame:x=>node.port.onmessage?.({data:{pcm16:new Int16Array(320).fill(x),rms:x/32768}})};
}

test('cold wall tap moves once during quiet overlap and disconnects on stop',async()=>{
  const tap=coldCapture();
  tap.script(0);tap.load();await new Promise(resolve=>setImmediate(resolve));
  tap.frame(0);tap.frame(0);tap.frame(0);
  assert.ok(tap.legacy.onaudioprocess);
  tap.script(0);tap.script(0);
  tap.frame(0);
  assert.equal(tap.legacy.onaudioprocess,null);
  tap.script(.5);tap.frame(3200);
  const late=tap.node().port.onmessage;
  tap.stop();late({data:{pcm16:[3000]}});
  assert.deepEqual(tap.captured,[0,0,0]);
  assert.deepEqual(tap.fed,[0,3200]);
  assert.equal(tap.node().detached,true);
});

for (const reason of ['speech','overlap','slow','blocked','closed']) {
  test('cold tap keeps a single capture path on '+reason,async()=>{
    const tap=coldCapture();
    if(reason==='speech')tap.script(.25);
    if(reason==='slow')tap.ctx.currentTime=.5;
    if(reason==='closed'){tap.stop();tap.legacy.onaudioprocess=null;}
    if(reason==='blocked')tap.reject(new Error('offline'));else tap.load();
    await new Promise(resolve=>setImmediate(resolve));
    if(reason==='overlap'){tap.frame(0);tap.frame(34);assert.equal(tap.node().detached,true);}
    else assert.equal(tap.node(),undefined);
    assert.equal(tap.legacy.onaudioprocess,reason==='closed'?null:tap.original);
    tap.script(.5);
    assert.deepEqual(tap.captured,reason==='speech'?[.25,.5]:reason==='closed'?[]:[.5]);
    assert.deepEqual(tap.fed,[]);
  });
}

test('cold wall tap returns to original capture on worklet failure',async()=>{
  const tap=coldCapture();
  tap.load();await new Promise(resolve=>setImmediate(resolve));
  tap.frame(0);tap.script(0);tap.frame(0);tap.script(0);tap.frame(0);
  assert.equal(tap.legacy.onaudioprocess,null);
  tap.node().onprocessorerror();
  tap.script(.5);
  assert.equal(tap.node().detached,true);
  assert.deepEqual(tap.captured,[0,0,.5]);
  assert.deepEqual(tap.fed,[0]);
});
