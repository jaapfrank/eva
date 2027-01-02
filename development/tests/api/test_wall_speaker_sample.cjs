const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/dashboard_static/eva-voice.js'), 'utf8');

function monitor(fetcher = async () => ({status:'no_speech'}), callbacks = {}) {
  const window = { AudioContext: function() {}, EvaDisplayNative:callbacks.native }, requests = [], matches = [];
  let paused = false;
  vm.runInNewContext(source, {
    window, AbortController, setTimeout, clearTimeout, btoa,
    fetch: async (url, opts) => {
      assert.equal(url, '/internal/v1/appliance/living/voice-check');
      const body = JSON.parse(opts.body);
      requests.push(body);
      const match = await fetcher(opts.signal);
      return {ok:true, json:async () => ({match})};
    }
  });
  const session = { pc:{}, speakerMon: window.createEvaLiveSpeakerMonitor({}, {
    ctx: {sampleRate:16000}, clientId:'wall', sharedFrames:true,
    isPaused: () => paused, onMatch: m => matches.push(m), ...callbacks
  }) };
  const verifier = window.createEvaWakeVerifier({session: () => session});
  const frame = new Int16Array(320).fill(127);
  function feed(count, rms = i => i%2 ? 0.006 : 0.011) {
    for (let i=0; i<count; i++) verifier.onFrame(frame, rms(i), 0.004);
  }
  return {pc:session.pc,mon:session.speakerMon, event: ev => window.evaWallSpeakerEvent(session, ev), feed, matches, requests, pause(on) {paused=on;}};
}

test('native task preview starts on the sixteenth voiced frame after a quiet lead', () => {
  let previews = 0;
  const f = monitor(undefined, {native: true, onPreviewReady: () => previews++});
  f.mon.taskCapture(true);
  f.feed(10, () => 0);
  f.feed(15);
  assert.equal(previews, 0);
  f.feed(1);
  assert.equal(previews, 1);
  f.feed(1, () => 0);
  assert.equal(previews, 1);
  f.feed(1, () => 0);
  assert.equal(previews, 2);
  const part=f.mon.previewPcm();
  f.feed(7, () => 0);
  assert.equal(previews, 3);
  const final=f.mon.previewPcm();
  assert.equal(part.quiet,false);
  assert.equal(final.quiet,true);
  assert.equal(part.voiceEnd,final.voiceEnd);
  assert.deepEqual(Buffer.concat([Buffer.from(part.pcm,'base64'),Buffer.from(final.from(part.samples),'base64')]),
    Buffer.from(final.pcm,'base64'));
});

test('wall forwards soft speech above its measured room floor for speaker verification', async () => {
  const f = monitor();
  f.feed(36);
  f.feed(12, () => 0);
  await f.mon.flush();
  assert.equal(f.requests.length, 1);
  assert.equal(f.requests[0].monitor_only, true);
  assert.equal(f.requests[0].client_id, 'wall');
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64, 'base64').length, 48 * 640);
  assert.deepEqual(f.matches, []);
  f.feed(29);
  await f.mon.flush();
  assert.equal(f.requests.length, 2, 'a no-speech result does not suppress the next sentence');
});

test('quiet room and steady hum do not become speaker samples', async () => {
  const f = monitor();
  f.feed(140, () => 0.0038);
  f.feed(180, () => 0.009);
  await f.mon.flush();
  assert.equal(f.requests.length, 0);
  f.feed(35);
  await f.mon.flush();
  assert.equal(f.requests.length, 1);
});

test('playback clears old input and revoked probes cannot update a new session', async () => {
  let release;
  const f = monitor(() => new Promise(resolve => { release = resolve; }));
  f.feed(16);
  f.pause(true);
  f.feed(120, () => 0.05);
  f.pause(false);
  f.feed(11);
  await f.mon.flush();
  assert.equal(f.requests.length, 0);
  f.feed(18);
  const a = f.mon.flush(), b = f.mon.flush();
  assert.equal(f.requests.length, 1);
  assert.equal(a,b);
  f.mon.stop();
  release({status:'household_voice_candidate'});
  await a;
  assert.deepEqual(f.matches, []);
});

test('wall checks the phrase once, without an isolated final word after 1.8 seconds', async () => {
  const f = monitor();
  f.feed(135);
  await f.mon.flush();
  assert.deepEqual(f.requests.map(r => Buffer.from(r.audio_pcm_b64, 'base64').length), [135 * 640]);
});

test('long speech retains a bounded recent window and clears on playback', async () => {
  const f = monitor();
  f.feed(415);
  await f.mon.flush();
  assert.deepEqual(f.requests.map(r => Buffer.from(r.audio_pcm_b64, 'base64').length), [200 * 640]);
  f.feed(110);
  f.pause(true);
  f.feed(1);
  await f.mon.flush();
  assert.equal(f.requests.length, 1);
});

test('discard an old label while verifying and after speech detection yields nothing', async () => {
  let label = '', next = {status:'household_voice_candidate', display_name:'Test'};
  const f = monitor(async () => next, {
    onChecking: () => { label = ''; },
    onMatch: match => { label = match.display_name; },
    onUnverified: () => { label = 'unverified'; }
  });
  f.feed(60);
  await f.mon.flush();
  assert.equal(label, 'Test');
  next = {status:'no_speech'};
  f.feed(48);
  const pending = f.mon.flush();
  assert.equal(label, '');
  await pending;
  assert.equal(label, 'unverified');
  f.mon.stop();
});

test('a follow-up supersedes an unfinished check and only its reply can label the wall', async () => {
  const calls = [];
  const f = monitor(signal => new Promise(resolve => calls.push({signal, resolve})));
  f.feed(65);
  const old = f.mon.flush();
  assert.equal(f.mon.flush(), old);
  f.feed(79);
  const current = f.mon.flush();
  assert.equal(calls.length, 2);
  assert.equal(calls[0].signal.aborted, true);
  calls[1].resolve({status:'unknown_voice'});
  await current;
  calls[0].resolve({status:'household_voice_candidate'});
  await old;
  assert.deepEqual(f.matches, [{status:'unknown_voice'}]);
});

test('local reply retires an unused sample even when it finishes late', async () => {
  let release;
  const f = monitor(() => new Promise(resolve => { release = resolve; }));
  f.feed(62);
  const old = f.mon.flush();
  f.mon.finishTurn();
  release({status:'household_voice_candidate'});
  await old;
  assert.deepEqual(f.matches, []);
});

test('an interruption retires the previous speaker once even before a delayed assistant finish', () => {
  const window = {};
  vm.runInNewContext(source, {window});
  for (const transcriptFirst of [true, false]) {
    const sess = {};
    let count = 0;
    const event = ev => window.evaStaleReply(sess, ev, () => count++);
    event({type:'turn.created', turn:{role:'assistant', id:'old'}});
    if (transcriptFirst) event({type:'input_transcript.added', text:'Een vraag'});
    assert.equal(count, transcriptFirst ? 1 : 0);
    event({type:'turn.created', turn:{role:'user'}});
    assert.equal(event({type:'turn.done', turn:{role:'assistant', id:'old'}}), true);
    assert.equal(count, 1);
  }
});

for (const [sound, count, level] of [
  ['coffee grinder', 220, i => 0.06 + 0.025 * Math.sin(i / 4)],
  ['door', 36, i => 0.32 * Math.exp(-i / 7)],
  ['footsteps', 125, i => i % 23 < 7 ? 0.08 : 0.002],
  ['cat', 64, i => 0.08 * Math.sin(i * Math.PI / 64)]
]) {
  test(sound + ' between questions cannot report a guest or contaminate the next sample', async () => {
    const changes = [];
    let known = true;
    const f = monitor(async () => ({status:known ? 'household_voice_candidate' : 'unknown_voice'}), {
      onChecking: () => changes.push('checking'), onUnverified: () => changes.push('released')
    });
    const start = () => f.event({type:'turn.created', turn:{role:'user'}});
    const end = transcript => f.event({type:'turn.done', turn:{role:'user', transcript}});
    start();
    f.feed(52);
    end('Hoe laat is het?');
    await f.mon.getPendingPromise();
    assert.equal(f.matches[0].status, 'household_voice_candidate');
    f.mon.finishTurn();
    known = false;
    changes.length = 0;
    f.feed(count, level);
    f.feed(43, () => 0);
    assert.equal(f.requests.length, 1);
    start();
    for (const delta of ['[',sound,'] …']) f.event({type:'input_transcript.added', delta});
    end('');
    f.event({type:'turn.created',turn:{role:'assistant'}});
    f.event({type:'delegation.created'});
    f.event({type:'response.function_call_arguments.done'});
    assert.deepEqual(changes, []);
    assert.equal(f.requests.length, 1);
    f.feed(count, level);
    f.feed(45, () => 0);
    f.feed(10);
    start();
    f.feed(40);
    end('En morgen?');
    f.event({type:'delegation.created'});
    f.event({type:'turn.created',turn:{role:'assistant'}});
    await f.mon.getPendingPromise();
    assert.deepEqual(changes, ['checking']);
    assert.equal(f.matches[1].status, 'unknown_voice');
    assert.equal(f.requests.length, 2);
    assert.equal(Buffer.from(f.requests[1].audio_pcm_b64,'base64').length, 50 * 640);
    f.mon.stop();
  });
}

test('late opening marker after a tap preserves immediate speech through negotiation', async () => {
  const f = monitor(undefined, {bufferingOpening: () => true});
  f.feed(50);
  f.feed(320, () => 0);
  f.feed(36, i => 0.32 * Math.exp(-i / 7));
  f.event({type:'turn.created',turn:{role:'user'}});
  f.event({type:'turn.done',turn:{role:'user',transcript:'Hoe laat is het?'}});
  await f.mon.getPendingPromise();
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64,'base64').length, 85 * 640);
  f.mon.stop();
});

test('hold only the current phrase through playback until the transcript arrives', async () => {
  const f = monitor();
  f.event({type:'input_audio_buffer.speech_started'});
  f.feed(54);
  f.event({type:'input_audio_buffer.speech_stopped'});
  f.event({type:'response.created'});
  f.pause(true);
  f.feed(120, () => 0.06);
  assert.equal(f.requests.length, 0);
  f.event({type:'conversation.item.input_audio_transcription.completed', transcript:'Ja.'});
  await f.mon.getPendingPromise();
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64,'base64').length, 54 * 640);
  f.mon.stop();
});

test('late text from a prior item cannot verify a different current speaker', async () => {
  const f = monitor();
  for (const item_id of ['first', 'second']) {
    f.event({type:'input_audio_buffer.speech_started', item_id});
    f.feed(item_id === 'first' ? 45 : 63);
    f.event({type:'input_audio_buffer.speech_stopped', item_id});
  }
  const done = item_id => f.event({type:'conversation.item.input_audio_transcription.completed',
    item_id, transcript:'Vraag'});
  done('first');
  assert.equal(f.requests.length, 0);
  done('second');
  await f.mon.getPendingPromise();
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64,'base64').length, 63 * 640);
  f.mon.stop();
});

test('V3 delegates before turn.done, with words on the turn or nested transcript item', async () => {
  for (const [first, delta, expected] of [['Wat', ' nu?', 1], ['Hoi', '', 1], ['', 'Morgen?', 1],
    ['[koffie', 'machine]', 0], ['', '', 0]]) {
    const f = monitor();
    f.event({type:'turn.created', turn:{role:'user', id:'user1', transcript:first}});
    f.feed(54);
    f.event({type:'input_transcript.added', item:{id:'chunk1', text:delta}});
    f.event({type:'delegation.created'});
    await f.mon.getPendingPromise();
    assert.equal(f.requests.length, expected);
    f.event({type:'turn.done', turn:{role:'user', id:'user1', transcript:first+delta}});
    await f.mon.getPendingPromise();
    assert.equal(f.requests.length, expected);
    f.mon.stop();
  }
});

test('a late final after another start cannot borrow the newer voice sample',async()=>{
  const f=monitor();
  f.feed(50);
  f.event({type:'turn.created',withoutSample:true,turn:{role:'user',id:'late'}});
  f.event({type:'turn.done',turn:{role:'user',id:'late',transcript:'Lees mijn bericht.'}});
  f.event({type:'delegation.created'});
  assert.equal(f.requests.length,0);
  assert.equal(f.mon.previewPcm(),null);
  f.event({type:'turn.created',turn:{role:'user',id:'new'}});
  f.feed(50);
  f.event({type:'turn.done',turn:{role:'user',id:'new',transcript:'De volgende vraag.'}});
  await f.mon.getPendingPromise();
  assert.equal(f.requests.length,1);
  f.mon.stop();
});

test('short wall follow-up gets its own check only after actual transcript words', async () => {
  let key = 'session:one';
  const f = monitor(undefined, {speakerTurn: () => key});
  for (const [id, frames, transcript] of [['one', 14, 'Ja hoor'], ['two', 18, 'En nu?'],
                                          ['three', 14, '[geluid]'], ['four', 11, 'Ja']]) {
    key = 'session:' + id;
    f.event({type:'turn.created', turn:{role:'user', id}});
    f.feed(frames);
    f.event({type:'turn.done', turn:{role:'user', id, transcript}});
    await f.mon.getPendingPromise();
    f.mon.finishTurn();
  }
  assert.deepEqual(f.requests.map(r => [r.speaker_turn, Buffer.from(r.audio_pcm_b64, 'base64').length]),
    [['session:one', 14 * 640], ['session:two', 18 * 640]]);
  f.mon.stop();
});

test('native microphone keeps quiet onsets across three turns and excludes playback', async () => {
  let key;
  const f = monitor(undefined, {native:true, speakerTurn: () => key});
  for (const id of ['one', 'two', 'three']) {
    key = 'session:' + id;
    f.pause(true);
    f.feed(75, () => .05);
    f.pause(false);
    f.feed(20, () => 0.0004);
    f.feed(26, i => i%2 ? 0.0015 : 0.003);
    f.event({type:'turn.created', turn:{role:'user', id}});
    f.event({type:'turn.done', turn:{role:'user', id, transcript:'Herken je mij?'}});
    await f.mon.getPendingPromise();
    assert.equal(f.mon.sampleStatus(), 'submitted');
    f.mon.finishTurn();
  }
  assert.deepEqual(f.requests.map(r => r.speaker_turn), ['session:one', 'session:two', 'session:three']);
  assert.ok(f.requests.every(r => Buffer.from(r.audio_pcm_b64, 'base64').length === 36 * 640));
  f.mon.stop();
});

test('local recognition and handoff cannot spend the same speaker sample twice', async () => {
  const f = monitor(undefined, {native:true, speakerTurn: () => 'session:one'});
  f.event({type:'turn.created',turn:{role:'user',id:'one'}});
  f.feed(44);
  f.event({type:'input_transcript.added',turn_id:'one',delta:'Een vraag'});
  let release;
  const recognition = new Promise(resolve => { release = resolve; });
  f.pc.evaHoldSpeaker('one', recognition);
  assert.equal(f.requests.length, 0);
  f.feed(30, () => 0.06);
  release();
  await recognition;
  await f.mon.getPendingPromise();
  assert.equal(f.requests.length, 1);
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64, 'base64').length, 44 * 640);
  f.event({type:'turn.done',turn:{role:'user',id:'one',transcript:'Een vraag'}});
  assert.equal(f.requests.length, 1);
  f.mon.stop();
});

test('a late local result cannot submit the next microphone window', async () => {
  const f = monitor(undefined, {native:true, speakerTurn: () => 'session:one'});
  f.event({type:'turn.created',turn:{role:'user',id:'one'}});
  f.feed(44);
  f.event({type:'input_transcript.added',turn_id:'one',delta:'Een vraag'});
  const recognition = Promise.resolve();
  f.pc.evaHoldSpeaker('one', recognition);
  f.mon.finishTurn();
  f.feed(44);
  await recognition;
  assert.equal(f.requests.length, 0);
  f.mon.stop();
});

for (const replaced of [false,true]) test('words after a handoff verify only the sealed microphone window, replaced='+replaced,async t=>{
  const f=monitor(undefined,{native:true,speakerTurn:()=> 'session:one'});
  t.after(()=>f.mon.stop());
  f.event({type:'turn.created',turn:{role:'user',id:'one'}});
  f.feed(44);
  f.pc.evaHoldSpeaker('one');
  f.event({type:'input_transcript.added',turn_id:'one',delta:'[stilte]'});
  assert.equal(f.requests.length,0);
  if (replaced) { f.mon.finishTurn(); f.feed(40); }
  f.event({type:'input_transcript.added',turn_id:'one',delta:'Een vraag'});
  await f.mon.getPendingPromise();
  assert.equal(f.requests.length,replaced?0:1);
  if (!replaced) assert.equal(f.requests[0].speaker_turn,'session:one');
  f.event({type:'turn.done',turn:{role:'user',id:'one',transcript:'Een vraag'}});
  await f.mon.getPendingPromise();
  assert.equal(f.requests.length,replaced?0:1);
});

test('a handoff with words starts one speaker check before the final transcript', async () => {
  const f=monitor(undefined,{native:true,speakerTurn:()=> 'session:one'});
  f.event({type:'turn.created',turn:{role:'user',id:'one'}});
  f.feed(44);
  f.event({type:'input_transcript.added',turn_id:'one',delta:'Een vraag'});
  f.pc.evaHoldSpeaker('prior');
  assert.equal(f.requests.length,0);
  f.pc.evaHoldSpeaker('one');
  await f.mon.getPendingPromise();
  assert.equal(f.requests[0].speaker_turn,'session:one');
  f.event({type:'turn.done',turn:{role:'user',id:'one',transcript:'Een vraag'}});
  assert.equal(f.requests.length,1);
  f.mon.stop();
});

test('only a matching handoff freezes the current voice before early assistant audio', async () => {
  const f=monitor(undefined,{native:true,speakerTurn:()=> 'session:one'});
  f.event({type:'turn.created',turn:{role:'user',id:'one'}});
  f.feed(18);
  f.pc.evaHoldSpeaker('prior');
  f.feed(31);
  f.pc.evaHoldSpeaker('one');
  f.feed(220,()=>0.06);
  assert.equal(f.requests.length,0);
  f.event({type:'turn.done',turn:{role:'user',id:'one',transcript:'Mijn vraag'}});
  await f.mon.getPendingPromise();
  assert.equal(f.requests[0].speaker_turn,'session:one');
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64,'base64').length,49*640);
  f.mon.stop();
});

test('native words survive delayed final and a later room sound, only within the same turn', async () => {
  let key='session:one';
  const f=monitor(undefined,{native:true,speakerTurn:()=>key});
  const first=()=>{
    f.feed(44);
    f.event({type:'turn.created',turn:{role:'user',id:'one'}});
    f.event({type:'input_transcript.added',turn_id:'one',delta:'Mijn vraag'});
    f.feed(40,()=>0);
    f.feed(29,()=>0.09);
  };
  first();
  assert.equal(f.requests.length,0);
  f.event({type:'turn.done',turn:{role:'user',id:'one',transcript:'Mijn vraag'}});
  await f.mon.getPendingPromise();
  assert.equal(Buffer.from(f.requests[0].audio_pcm_b64,'base64').length,(44+35)*640);
  f.mon.finishTurn();
  first();
  key='session:two';
  f.event({type:'turn.created',turn:{role:'user',id:'two'}});
  f.event({type:'turn.done',turn:{role:'user',id:'one',transcript:'Mijn vraag'}});
  f.feed(54);
  f.event({type:'turn.done',turn:{role:'user',id:'two',transcript:'Andere vraag'}});
  await f.mon.getPendingPromise();
  assert.equal(f.requests.length,2);
  assert.equal(f.requests[1].speaker_turn,key);
  assert.equal(Buffer.from(f.requests[1].audio_pcm_b64,'base64').length,54*640);
  f.mon.stop();
});

test('late text keeps the voiced part of a full native window, never an older turn', async () => {
  let key='session:first';
  const f=monitor(undefined,{native:true,speakerTurn:()=>key});
  const feed=(count, value)=> {
    for(let i=0;i<count;i++)
      f.mon.feed(new Int16Array(320).fill(value),value ? (i%2 ? .012 : .026) : 0,.004);
  };
  const submit=async id=>{
    f.event({type:'turn.done',turn:{role:'user',id,transcript:'Een vraag'}});
    await f.mon.getPendingPromise();
    const pcm=Buffer.from(f.requests.at(-1).audio_pcm_b64,'base64');
    f.mon.finishTurn();
    return Array.from({length:pcm.length/640},(_,i)=>pcm.readInt16LE(i*640));
  };
  const start=id=>{
    key='session:'+id;
    f.event({type:'turn.created',turn:{role:'user',id}});
    feed(200,id==='first'?100:400);
    f.event({type:'input_transcript.added',turn_id:id,delta:'Een'});
  };
  try {
    start('first');
    feed(35,0);
    feed(45,300);
    const first=await submit('first');
    assert.deepEqual(first,Array(191).fill(100).concat(Array(9).fill(0)));
    start('second');
    feed(32,0);
    feed(55,200);
    const second=await submit('second');
    assert.deepEqual(second,Array(113).fill(400).concat(Array(32).fill(0),Array(55).fill(200)));
    assert.deepEqual(f.requests.map(r=>r.speaker_turn),['session:first','session:second']);
  } finally { f.mon.stop(); }
});
