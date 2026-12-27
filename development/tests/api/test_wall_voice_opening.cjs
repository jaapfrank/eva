const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

// The same wall entry point covers both opening and verified playback.
require('./wall_core_voice.cjs');
require('./wall_view.cjs');

const source = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/wall_dashboard_html.py'), 'utf8');
const script = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/dashboard_static/eva-voice.js'), 'utf8');
const policy = {};
vm.runInNewContext(script,{window:policy});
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
  const oldReply={textContent:'Oude zin',classList:{remove(){oldReply.hidden=true;}}};
  const audio = { playCount: 0, async play() { this.playCount++; } };
  let peer, tick;
  const now = 1000000;
  const sandbox = vm.createContext({
    replyHideTimer:null,
    $: key => key.startsWith('eva-reply-') ? oldReply : key === 'eva-orb-btn' ? button : key === 'wall-rt-audio' ? audio : statusEl,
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
    wallClientId: 'fixture', evaSpeaking: false, snapshot: { language: 'nl-NL', realtime_voice:{model:'gpt-realtime-2.1',voice:'juniper'} },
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
          session_id:codex ? 'rt_cdx_'+'a'.repeat(32) : null, answer_sdp: 'fixture', protocol: codex ? 'codex_v3' : 'openai_realtime'
        }) };
      }
      actions.push({ url, body: JSON.parse(opts.body) });
      return { ok: status === 200, status, json: async () => result };
    },
  });
  const window={};
  vm.runInContext(fs.readFileSync(path.resolve(__dirname,
    '../../../src/eva/adapters/api/dashboard_static/eva-wall-live.js'), 'utf8'),sandbox);
  vm.runInNewContext(script,{window,fetch:()=>assert.fail('an extra request was made')});
  for (const name of ['evaWallSpeakerEvent','evaStaleReply','evaConversationPause','evaFinishExchange','evaFollowupMs','evaCancelClosure'])
    sandbox.window[name]=window[name];
  vm.runInContext(source.slice(start, end), sandbox);
  const launchCall = (initialPrompt = 'hallo') => sandbox.startWallLiveCall({ wokenByVoice: true, initialPrompt });
  if (launch) await launchCall();
  return { speaking:()=>sandbox.evaSpeaking, oldReply, monitor: m => { sandbox.wallLiveSession.speakerMon = m; }, start: launchCall, get microphoneRequests() { return microphoneRequests; }, get offers() { return offers; }, dc, sent, actions, stopped, chimes, timers, audio, ontrack: event => peer.ontrack(event),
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
  assert.equal(f.oldReply.hidden,true);
  assert.equal(f.oldReply.textContent,'');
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

test('Realtime decides using its own complete answer without a second request', async () => {
  for (const [user,reply,close] of [
    ['Hang op.', 'Ik hang op.',true],
    ['Sluit het gesprek maar af.', 'Oké, ik verbreek de verbinding.',true],
    ['Niet ophangen.', 'Goed, ik wacht.',false],
    ['Ik weet genoeg, ik ga koken.', 'Eet smakelijk!',true],
    ['Bedankt!', 'Prima, welke datum zal ik invullen?',false],
    ['Ik ga nu.', 'Helemaal goed. Tot later!',true],
    ['Dat was het.', 'Prima, fijne avond.',true],
    ['Ik ga slapen.', 'Tot morgen, slaap lekker alvast.',true],
    ['Wat zeg jij als ik doei zeg?', 'Ik zeg vaak “tot later”.',false],
    ['Hoe zeg ik dat?', 'Zeg dan tot later.',false],
    ['Ik ben zo terug.', 'Ik wacht wel even.',false],
    ['Bedankt, maar ik wil nog iets vragen.', 'Ja hoor.',false],
    ['Wat is het menu?', 'Eet smakelijk! Wil je de ingrediënten?',false],
    ['Ik bedoel morgen.', 'Wat wil je tot morgen?',false]
  ]) {
    const f=await fixture();
    f.open();
    await f.message({type:'session.started'});
    await f.message({type:'turn.done',turn:{role:'user',transcript:user}});
    await f.message({type:'delegation.created'});
    f.idle(44000);
    assert.deepEqual(f.stopped,[]);
    await f.message({type:'turn.done',turn:{role:'assistant',transcript:reply}});
    f.elapse(1400);
    f.idle(2600);
    assert.equal(f.stopped.length,close?1:0,reply);
    if (!close) {
      f.idle(119900);
      assert.deepEqual(f.stopped,[]);
      f.idle(120000);
      assert.deepEqual(f.stopped,[null]);
    }
    assert.deepEqual(f.actions,[]);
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

test('a new user turn or delegation cancels the last sign-off', async () => {
  for (const event of [{type:'turn.created',turn:{role:'user'}},{type:'delegation.created'}]) {
    const f=await fixture();
    f.open();
    await f.message({type:'session.started'});
    await f.message({type:'turn.done',turn:{role:'user',transcript:'Ik heb genoeg gehoord.'}});
    await f.message({type:'turn.done',turn:{role:'assistant',transcript:'Tot later!'}});
    await f.message(event);
    f.elapse(1400);
    f.idle(53000);
    assert.deepEqual(f.stopped,[]);
  }
});

test('an interrupted answer never consumes the new request or judges it against the old reply', async () => {
  for (const ids of [false,true]) {
    const f=await fixture();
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
    assert.deepEqual(f.stopped,[]);
    if (!ids) await send('turn.created','assistant','fresh');
    await send('turn.done','assistant','fresh','Morgen pas om acht uur.');
    f.elapse(1400);
    f.idle(40000);
    assert.deepEqual(f.stopped,[]);
    assert.deepEqual(f.actions,[]);
  }
});

test('wall data channel requires words before verifying either protocol', async () => {
  for (const codex of [true,false]) {
    const f = await fixture({codex});
    f.open();
    let checks = 0;
    f.monitor({flush: () => checks++});
    if (codex) {
      await f.message({type:'turn.created',turn:{role:'user'}});
      await f.message({type:'turn.done',turn:{role:'user',transcript:'(gerommel)'}});
      await f.message({type:'turn.created',turn:{role:'assistant'}});
      assert.equal(checks, 0);
      await f.message({type:'turn.created',turn:{role:'user'}});
      await f.message({type:'input_transcript.added',delta:'Hoe gaat het?'});
      await f.message({type:'delegation.created'});
      assert.equal(checks, 1);
      await f.message({type:'turn.done',turn:{role:'user',transcript:'Hoe gaat het?'}});
    } else {
      await f.message({type:'input_audio_buffer.speech_started'});
      await f.message({type:'input_audio_buffer.speech_stopped'});
      await f.message({type:'conversation.item.input_audio_transcription.completed',transcript:'...'});
      assert.equal(checks, 0);
      await f.message({type:'input_audio_buffer.speech_started'});
      await f.message({type:'input_audio_buffer.speech_stopped'});
      await f.message({type:'conversation.item.input_audio_transcription.completed',transcript:'Ja'});
    }
    assert.equal(checks, 1);
  }
});

test('the previous Core deadline cannot hang up during an interruption or verified playback', async () => {
  for (const [role,id] of [['user','next'],['assistant','core_current']]) {
    const f=await fixture();
    f.open();
    await f.message({type:'session.started'});
    await f.message({type:'delegation.created'});
    assert.ok([...f.timers.values()].some(t=>t.ms===65000));
    await f.message({type:'turn.created',turn:{role,id}});
    f.elapse(65000);
    assert.deepEqual(f.stopped,[]);
    await f.message({type:'delegation.created'});
    f.elapse(65000);
    assert.equal(f.stopped.length,1);
  }
});

test('a finished local file releases speaker sampling immediately, live RTP still gets its tail',async()=>{
  for (const id of ['core_123','direct']) {
    const f=await fixture();
    f.open();
    await f.message({type:'session.started'});
    const turn={id,role:'assistant',transcript:'Antwoord.'};
    await f.message({type:'turn.created',turn});
    assert.equal(f.speaking(),true);
    await f.message({type:'turn.done',turn});
    assert.equal(f.speaking(),id==='direct');
    f.elapse(1400);
    assert.equal(f.speaking(),false);
  }
});
