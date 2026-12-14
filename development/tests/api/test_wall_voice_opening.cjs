const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/wall_dashboard_html.py'), 'utf8');
const start = source.indexOf('  async function startWallLiveCall(');
const end = source.indexOf('  function handleWallWakeTrigger(', start);
assert.ok(start >= 0 && end > start);

async function fixture({ codex = true, status = 200, result = {}, launch = true, buffered = false,
  microphone = async () => ({ getAudioTracks: () => [] }) } = {}) {
  const timers = new Map(), sent = [], actions = [], stopped = [], chimes = [];
  let timer = 0, microphoneRequests = 0, offers = 0;
  const dc = { readyState: 'connecting', send: raw => sent.push(JSON.parse(raw)) };
  const button = { classList: { add() {} } };
  const statusEl = {};
  const audio = { playCount: 0, async play() { this.playCount++; } };
  let peer;
  const sandbox = vm.createContext({
    $: key => key === 'eva-orb-btn' ? button : key === 'wall-rt-audio' ? audio : statusEl,
    AbortController,
    MediaStream: class { constructor(tracks) { this.tracks = tracks; } },
    window: buffered ? {
      EvaDisplayNative: {}, createEvaLiveSpeakerMonitor: () => ({}),
      createEvaWakeTail: () => ({prepare(){}, abort(){assert.fail('premature abort');}, async finish(){return 'volledige vraag';}})
    } : {},
    RTCPeerConnection: class {
      constructor() { peer = this; }
      createDataChannel() { return dc; }
      async createOffer() { return { sdp: 'fixture' }; }
      async setLocalDescription() {}
      async setRemoteDescription() {}
      get iceGatheringState() { return 'complete'; }
      addTrack() {}
    },
    navigator: { mediaDevices: { getUserMedia: () => { microphoneRequests++; return microphone(); } } },
    wallLiveSession: null, wallLiveOpening: false, wallLiveIdleTimer: null, currentSpeechAudio: null,
    wallClientId: 'fixture', evaSpeaking: false, snapshot: { language: 'nl-NL' },
    touchActivity() {}, touchWallLiveActivity() {}, stopWakeWordSentinel() {},
    playWakeChime: kind => chimes.push(kind),
    stopWallLiveCall: reason => { stopped.push(reason); sandbox.wallLiveSession = null; },
    setTimeout: (callback, ms) => { timers.set(++timer, { callback, ms }); return timer; },
    clearTimeout: id => timers.delete(id), setInterval() {},
    fetchSnapshot: async () => {},
    fetch: async (url, opts) => {
      if (url.endsWith('/webrtc')) {
        offers++;
        return { ok: true, json: async () => ({
          answer_sdp: 'fixture', protocol: codex ? 'codex_v3' : 'openai_realtime'
        }) };
      }
      actions.push({ url, body: JSON.parse(opts.body) });
      return { ok: status === 200, status, json: async () => result };
    },
  });
  vm.runInContext(source.slice(start, end), sandbox);
  const launchCall = (initialPrompt = 'hallo') => sandbox.startWallLiveCall({ wokenByVoice: true, initialPrompt });
  if (launch) await launchCall();
  return { start: launchCall, get microphoneRequests() { return microphoneRequests; }, get offers() { return offers; }, dc, sent, actions, stopped, chimes, timers, audio, ontrack: event => peer.ontrack(event),
    connection(state) { peer.connectionState = state; peer.onconnectionstatechange(); },
    message: data => dc.onmessage({ data: JSON.stringify(data) }),
    open: () => { dc.readyState = 'open'; dc.onopen(); },
    elapse: ms => { for (const [id, t] of [...timers]) if (t.ms <= ms) { timers.delete(id); t.callback(); } },
  };
}

test('wall sends the wake remainder once only after provider readiness, including on a slow start', async () => {
  const f = await fixture();
  f.open();
  f.elapse(5000);
  assert.deepEqual(f.sent, []);
  assert.deepEqual(f.stopped, []);
  assert.deepEqual(f.chimes, ['wake']);
  await f.message({ type: 'session.started' });
  await f.message({ type: 'session.started' });
  assert.deepEqual(f.sent.map(m => m.channel), ['commentary', 'speakable']);
  assert.equal(f.sent[1].content[0].text, 'hallo');
  f.elapse(11000);
  assert.deepEqual(f.stopped, []);
});

test('wall preserves readiness if event processing precedes onopen', async () => {
  const f = await fixture();
  await f.message({ type: 'session.started' });
  assert.deepEqual(f.sent, []);
  f.open();
  assert.equal(f.sent.filter(m => m.channel === 'speakable').length, 1);
});

test('wall never sends the remainder into an unready call and times out explicitly', async () => {
  const f = await fixture();
  f.open();
  f.elapse(11000);
  assert.deepEqual(f.sent, []);
  assert.match(f.stopped[0], /duurde te lang/);
  await f.message({ type: 'session.started' });
  assert.deepEqual(f.sent, []);
});

function command(id = 'fixture-command') {
  return { type: 'response.function_call_arguments.done', call_id: id,
    name: 'delegeer_aan_eva', arguments: JSON.stringify({ verzoek: 'Zet testlamp aan' }) };
}

test('non-Codex wall keeps its direct opening and reports one real command receipt', async () => {
  const f = await fixture({ codex: false, result: { reply_text: 'Testlamp staat aan.' } });
  f.open();
  assert.deepEqual(f.sent.map(m => m.type), ['conversation.item.create', 'response.create']);
  await Promise.all([f.message(command()), f.message(command())]);
  assert.equal(f.actions.length, 1);
  assert.equal(f.actions[0].body.text, 'Zet testlamp aan');
  const outputs = f.sent.filter(m => m.item?.type === 'function_call_output');
  assert.equal(outputs.length, 1);
  assert.deepEqual(JSON.parse(outputs[0].item.output), { resultaat: 'Testlamp staat aan.' });
});

for (const status of [200, 503]) {
  test('wall never claims success when no verified result is returned (' + status + ')', async () => {
    const f = await fixture({ codex: false, status });
    f.open();
    await f.message(command());
    const output = f.sent.find(m => m.item?.type === 'function_call_output');
    assert.match(JSON.parse(output.item.output).fout, /niet/);
    assert.doesNotMatch(output.item.output, /Uitgevoerd/);
  });
}


test('second wake while the mic is pending cannot supersede the first utterance', async () => {
  let release;
  const microphone = new Promise(resolve => { release = resolve; });
  const f = await fixture({ launch: false, microphone: () => microphone });
  const first = f.start('hallo');
  const second = f.start('dit is een dubbele wake');
  release({ getAudioTracks: () => [] });
  await Promise.all([first, second]);
  assert.equal(f.microphoneRequests, 1);
  assert.equal(f.offers, 1);
  f.open();
  await f.message({ type: 'session.started' });
  assert.deepEqual(f.sent.filter(m => m.channel === 'speakable').map(m => m.content[0].text), ['hallo']);
});

test('a microphone rejection releases the opening guard for the next wake', async () => {
  let failed = true;
  const f = await fixture({ launch: false, microphone: async () => {
    if (failed) throw new Error('test microphone denial');
    return { getAudioTracks: () => [] };
  } });
  await f.start();
  assert.match(f.stopped[0], /Microfoontoegang geweigerd/);
  assert.equal(f.offers, 0);
  failed = false;
  await f.start('nieuw');
  assert.equal(f.offers, 1);
  f.open();
  await f.message({ type: 'session.started' });
  assert.equal(f.sent.find(m => m.channel === 'speakable').content[0].text, 'nieuw');
});

test('wall plays a streamless incoming WebRTC audio track', async () => {
  const f = await fixture();
  const track = { kind: 'audio' };
  f.ontrack({ streams: [], track });
  assert.equal(f.audio.srcObject?.tracks[0], track);
  assert.equal(f.audio.playCount, 1);
});

test('wall preserves the provider stream when supplied', async () => {
  const f = await fixture();
  const stream = {};
  f.ontrack({ streams: [stream], track: { kind: 'audio' } });
  assert.equal(f.audio.srcObject, stream);
  assert.equal(f.audio.playCount, 1);
});

test('wall retains the same call across a transient disconnect and never replays the prompt', async () => {
  const f = await fixture();
  f.open();
  await f.message({type: 'session.started'});
  f.connection('disconnected');
  f.elapse(3000);
  assert.deepEqual(f.stopped, []);
  f.connection('connected');
  f.elapse(4600);
  assert.deepEqual(f.stopped, []);
  assert.equal(f.offers, 1);
  assert.equal(f.sent.filter(m => m.channel === 'speakable').length, 1);
  f.connection('disconnected');
  f.elapse(4600);
  assert.equal(f.stopped.length, 1);
  assert.equal(f.offers, 1);
});

test('a real provider turn without the start marker survives the dial timeout', async () => {
  const f=await fixture();
  f.open();
  await f.message({type:'turn.created',turn:{role:'user'}});
  await f.message({type:'input_transcript.added',delta:'test'});
  f.elapse(11000);
  assert.deepEqual(f.stopped,[]);
  await f.message({type:'session.started'});
  assert.deepEqual(f.sent,[]); // Already live, never replay the opening.
});

test('a muted display does not lose its opening to premature input events', async () => {
  const track={enabled:true};
  const f=await fixture({launch:false,buffered:true,microphone:async()=>({getAudioTracks:()=>[track]})});
  await f.start('');
  f.open();
  await f.message({type:'turn.created',turn:{role:'user'}});
  await f.message({type:'input_transcript.added',delta:'test'});
  assert.equal(track.enabled,false);
  assert.deepEqual(f.sent,[]);
  await f.message({type:'session.started'});
  await f.message({type:'session.started'});
  assert.deepEqual(f.sent.filter(m=>m.channel==='speakable').map(m=>m.content[0].text),['volledige vraag']);
  assert.equal(track.enabled,true);
});

test('a lone user marker cannot keep an unconfirmed channel open indefinitely', async () => {
  const f=await fixture();
  f.open();
  await f.message({type:'turn.created',turn:{role:'user'}});
  f.elapse(11000);
  assert.equal(f.stopped.length,1);
  assert.deepEqual(f.sent,[]);
});
