const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/wall_dashboard_html.py'), 'utf8');
const script = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/dashboard_static/eva-voice.js'), 'utf8');
const policy = {};
vm.runInNewContext(script,{window:policy});
const start = source.indexOf('  async function startWallLiveCall(');
const end = source.indexOf('  function handleWallWakeTrigger(', start);
assert.ok(start >= 0 && end > start);

async function fixture({ codex = true, review = null, status = 200, result = {}, launch = true, buffered = false,
  microphone = async () => ({ getAudioTracks: () => [] }) } = {}) {
  const timers = new Map(), sent = [], actions = [], stopped = [], chimes = [];
  let timer = 0, microphoneRequests = 0, offers = 0;
  const dc = { readyState: 'connecting', send: raw => sent.push(JSON.parse(raw)) };
  const button = { classList: { add() {} } };
  const statusEl = {};
  const audio = { playCount: 0, async play() { this.playCount++; } };
  let peer, tick;
  const now = 1000000;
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
    touchActivity() {}, touchWallLiveActivity() {sandbox.wallLiveLastActivityMs=now;},
    Date:{now:()=>now}, WALL_LIVE_INITIAL_LISTEN_MS:20000, wallLiveLastActivityMs:now,
    noteWallSpokenTurnActivity() {}, showEvaReply() {}, stopWakeWordSentinel() {},
    playWakeChime: kind => chimes.push(kind),
    stopWallLiveCall: reason => { stopped.push(reason); sandbox.wallLiveSession = null; },
    setTimeout: (callback, ms) => { timers.set(++timer, { callback, ms }); return timer; },
    clearTimeout: id => timers.delete(id), setInterval(fn) {tick=fn;},
    fetchSnapshot: async () => {},
    fetch: async (url, opts) => {
      if (url.endsWith('/webrtc')) {
        offers++;
        return { ok: true, json: async () => ({
          session_id:review ? 'rt_cdx_'+'a'.repeat(32) : null, answer_sdp: 'fixture', protocol: codex ? 'codex_v3' : 'openai_realtime'
        }) };
      }
      actions.push({ url, body: JSON.parse(opts.body) });
      return { ok: status === 200, status, json: async () => result };
    },
  });
  const window={};
  vm.runInNewContext(script,{window,AbortController,setTimeout,clearTimeout,fetch:(url,opts)=>{
    assert.equal(url,'/internal/v1/appliance/living/realtime/closure');
    return review(opts);
  }});
  for (const name of ['evaStaleReply','evaConversationPause','evaReviewExchange','evaFollowupMs','evaCancelClosure'])
    sandbox.window[name]=window[name];
  vm.runInContext(source.slice(start, end), sandbox);
  const launchCall = (initialPrompt = 'hallo') => sandbox.startWallLiveCall({ wokenByVoice: true, initialPrompt });
  if (launch) await launchCall();
  return { start: launchCall, get microphoneRequests() { return microphoneRequests; }, get offers() { return offers; }, dc, sent, actions, stopped, chimes, timers, audio, ontrack: event => peer.ontrack(event),
    idle(ms) {sandbox.wallLiveLastActivityMs=now-ms; tick();},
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

test('a closing phrase must stand on its own', () => {
  const {evaConversationPause:pause} = policy;
  for (const text of ['Doei', 'doeg', 'we sluiten het gesprek', 'sluit het gesprek',
      'stop het gesprek', 'tot zo Eva', 'Hé Eva, bedankt!', 'dank je wel Eva', 'Dankjewel, tot morgen.',
      'Oké, dat was het, bedankt!', 'Hang maar op', 'Welterusten', 'Tot de volgende keer']) {
    assert.equal(pause(text),'close',text);
  }
  for (const text of ['Bedankt, maar nog iets','Dag Eva', 'niet ophangen','Als ik doei zeg, stop je dan?',
      'herinner me aan “bedankt”','sluit de gordijnen in de woonkamer', 'Dat was het eerste deel',
      'Tot morgen regent het', 'Bedankt en hoe laat is het?']) assert.notEqual(pause(text),'close',text);
  assert.notEqual(pause('Wacht even'),'close');
  assert.equal(pause('', 'Doei!'),'close');
});

test('both protocols close after the reply, with a chance to interrupt', async () => {
  for (const codex of [true,false]) {
    const f = await fixture({codex});
    f.open();
    if (codex) await f.message({type:'session.started'});
    const speak = () => f.message(codex ? {type:'turn.created',turn:{role:'user'}}
      : {type:'input_audio_buffer.speech_started'});
    const goodbye = async () => {
      await speak();
      if (codex) await f.message({type:'turn.done',turn:{role:'user',transcript:'Bedankt!'}});
      else {
        await f.message({type:'input_audio_buffer.speech_stopped'});
        await f.message({type:'conversation.item.input_audio_transcription.completed',transcript:'Bedankt!'});
      }
      f.idle(4200);
      assert.deepEqual(f.stopped,[]);
      await f.message(codex ? {type:'turn.created',turn:{role:'assistant'}} : {type:'response.created'});
      f.idle(38000);
      assert.deepEqual(f.stopped,[]);
      await f.message(codex ? {type:'turn.done',turn:{role:'assistant',transcript:'Graag gedaan!'}}
        : {type:'response.done'});
      f.elapse(1400);
      f.idle(2000);
      assert.deepEqual(f.stopped,[]);
    };
    await goodbye();
    await speak();
    f.idle(45000);
    assert.deepEqual(f.stopped,[]);
    await goodbye();
    f.idle(2600);
    assert.deepEqual(f.stopped,[null]);
  }
});

test('followup waits longer for an open question, bounds silence and protects work', async () => {
  for (const [reply,ms] of [['Dat is morgen.',23000],['Zeg maar wanneer je wilt beginnen.',71000]]) {
    const f=await fixture({review:async()=>({ok:true,json:async()=>({decision:'listen',seconds:ms/1000})})});
    f.open();
    await f.message({type:'session.started'});
    await f.message({type:'turn.done',turn:{role:'user',transcript:'Bedankt, maar wat nu?'}});
    await f.message({type:'delegation.created'});
    f.idle(44000);
    assert.deepEqual(f.stopped,[]);
    await f.message({type:'turn.done',turn:{role:'assistant',transcript:reply}});
    await new Promise(resolve=>setImmediate(resolve));
    f.elapse(1400);
    f.idle(ms-100);
    assert.deepEqual(f.stopped,[]);
    f.idle(ms+100);
    assert.deepEqual(f.stopped,[null]);
  }
});

test('a provider response can finish before the speaker has played the audio',async()=>{
  const f=await fixture({codex:false});
  f.open();
  for (const type of ['input_audio_buffer.speech_started','input_audio_buffer.speech_stopped',
      'conversation.item.input_audio_transcription.completed','response.created',
      'output_audio_buffer.started','response.done']) await f.message({type,transcript:'Doei!'});
  f.idle(8000);
  assert.deepEqual(f.stopped,[]);
  await f.message({type:'output_audio_buffer.stopped'});
  f.idle(2600);
  assert.deepEqual(f.stopped,[null]);
});

test('missing final events never keep the live uplink indefinitely',async()=>{
  const f=await fixture();
  f.open();
  await f.message({type:'session.started'});
  await f.message({type:'turn.created',turn:{role:'user'}});
  f.idle(61000);
  assert.deepEqual(f.stopped,[]);
  f.idle(120000);
  assert.deepEqual(f.stopped,[null]);
});

test('a late end decision cannot close a new user turn or a delegated request', async () => {
  for (const event of [{type:'turn.created',turn:{role:'user'}},{type:'delegation.created'}]) {
    let finish, posted;
    const f=await fixture({review:opts=>new Promise(resolve=>{finish=resolve;posted=opts;})});
    f.open();
    await f.message({type:'session.started'});
    await f.message({type:'turn.done',turn:{role:'user',transcript:'Ik heb genoeg gehoord.'}});
    await f.message({type:'turn.done',turn:{role:'assistant',transcript:'Helemaal goed.'}});
    assert.deepEqual(JSON.parse(posted.body), {
      session_id:'rt_cdx_'+'a'.repeat(32),client_id:'fixture',turn:1,
      user:'Ik heb genoeg gehoord.',reply:'Helemaal goed.',previous:'unknown'
    });
    await f.message(event);
    assert.ok(posted.signal.aborted);
    finish({ok:true,json:async()=>({decision:'end'})});
    await new Promise(resolve=>setImmediate(resolve));
    f.elapse(1400);
    f.idle(53000);
    assert.deepEqual(f.stopped,[]);
  }
});

test('same transcript follows the actual judgment and rejects malformed model output', async () => {
  for (const [result,limit] of [[{decision:'end'},2500],[{decision:'expect',seconds:82},82000],
        [{decision:'listen',seconds:3},120000],[{decision:'end now'},120000],[null,120000]]) {
    const f=await fixture({review:async()=>({ok:true,json:async()=>result})});
    f.open();
    await f.message({type:'session.started'});
    await f.message({type:'turn.done',turn:{role:'user',transcript:'Dat helpt.'}});
    await f.message({type:'turn.done',turn:{role:'assistant',transcript:'Fijn.'}});
    await new Promise(resolve=>setImmediate(resolve));
    f.elapse(1400);
    f.idle(limit-100);
    assert.deepEqual(f.stopped,[]);
    f.idle(limit+100);
    assert.deepEqual(f.stopped,[null]);
    assert.deepEqual(f.actions,[]);
  }
});

test('an interrupted answer never consumes the new request or judges it against the old reply', async () => {
  for (const ids of [false,true]) {
    const seen=[];
    const f=await fixture({review:async opts=>{
      seen.push(JSON.parse(opts.body)); return {ok:true,json:async()=>({decision:'end'})};
    }});
    f.open();
    await f.message({type:'session.started'});
    const send=(type,role,id,transcript)=>f.message({type,turn:{role,id:ids?id:undefined,transcript}});
    await send('turn.created','assistant','old');
    await send('turn.created','user','new');
    await send('turn.done','user','new','En morgen dan?');
    if (ids) await send('turn.created','assistant','fresh');
    await send('turn.done','assistant','old','Tot straks.');
    f.elapse(1400);
    f.idle(30000);
    assert.deepEqual(seen,[]);
    assert.deepEqual(f.stopped,[]);
    if (!ids) await send('turn.created','assistant','fresh');
    await send('turn.done','assistant','fresh','Morgen pas om acht uur.');
    assert.equal(seen.length,1);
    assert.equal(seen[0].user,'En morgen dan?');
    assert.equal(seen[0].reply,'Morgen pas om acht uur.');
  }
});
