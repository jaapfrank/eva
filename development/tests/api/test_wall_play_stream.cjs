// Wall audio handoff without a new WebRTC peer, WebAudio context or microphone.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const src = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/dashboard_static/eva-voice.js'), 'utf8');
const tick = () => new Promise(resolve=>setImmediate(resolve));

function wall(mode, schedule=setTimeout, delayedTrack=false, turnReply={}, receiver, frameMs) {
  const calls=[], signals=[], errors=[], chunks=[], urls=[], audio=[];
  const now={ms:0};
  let output, opened, controller, releaseHeaders;
  const element={muted:false};
  const pc={ontrack({track}){
    element.muted=false;
    element._evaBoostGraph={track,gain:{gain:{value:1}}};
  },addEventListener(){}};
  const dc={readyState:'open', onmessage(){}, addEventListener(){}, send(){}};
  const track={kind:'audio'};
  const deliver=event=>dc.onmessage({data:JSON.stringify(event)});
  class Player {
    constructor() { audio.push(this); }
    async play() {
      if (this.src==='blob:wall') {
        output=this;
        queueMicrotask(opened);
      } else {
        this.onplaying();
        this.onended();
      }
    }
    pause() { this.paused=true; }
    removeAttribute(){ this.released=this.src; this.src=''; }
    load() {}
  }
  class MediaSource {
    static isTypeSupported(mime) {return mode!=='unsupported' && mime==='audio/mpeg';}
    addEventListener(type, cb) {if (type==='sourceopen') opened=cb;}
    addSourceBuffer(mime) {
      assert.equal(mime,'audio/mpeg');
      return {appendBuffer(bytes) {
        chunks.push([...bytes]);
        output.onplaying();
        queueMicrotask(this.onupdateend);
      }};
    }
    endOfStream() {output.onended();}
  }
  const URL={createObjectURL:()=>'blob:wall', revokeObjectURL:url=>urls.push(url)};
  async function fetch(url, opts) {
    const body=JSON.parse(opts.body);
    calls.push(body);
    signals.push(opts.signal);
    if (!body.speech_for) return Response.json({turn_id:body.turn_id,text:'Voorbeeld.',...turnReply});
    if (mode==='old' || mode==='unsupported') return Response.json({turn_id:body.speech_for,wav:'UklG'});
    if (mode==='delayed') await new Promise(resolve=>releaseHeaders=resolve);
    return new Response(new ReadableStream({start(c){controller=c;}}),
      {headers:{'content-type':'application/x-ndjson; charset=UTF-8',
        ...(frameMs ? {'X-Eva-PCM-Frame-Ms':frameMs} : {})}});
  }
  const window={EvaDisplayNative:{},MediaSource,document:{
    getElementById:id=>id==='wall-rt-audio' ? element : null
  }};
  const queued=[];
  const clock={currentTime:1,sampleRate:48000,
    createBuffer(_,len,rate){return {duration:len/rate,getChannelData:()=>new Float32Array(len)};},
    createBufferSource(){return {connect(){},disconnect(){},stop(){this.stopped=true;},
      start(when){this.when=when;queued.push(this);}};}
  };
  if (mode==='pcm') {
    window.evaNativeMic={speaker:()=>({gate(){},pcm:()=>window.evaBrowserPcm({context:clock})})};
  }
  vm.runInNewContext(src,{window, MediaSource, ReadableStream, URL, fetch,
    atob, TextDecoder, TextEncoder, AbortController, setTimeout:schedule, clearTimeout,
    Audio:Player, Date:{now:()=>now.ms}});
  window.evaBindCoreVoice(pc,dc,{protocol:'codex_v3',media:'input',direct_dialogue:true,
    session_id:'mic',turn_token:'opaque',display_audio:true,display_pcm:mode==='pcm'}, msg=>errors.push(msg));
  if (!delayedTrack) pc.ontrack({track,receiver,streams:[{}]});
  deliver({type:'session.started'});
  const turn={id:'u',role:'user',transcript:'Lees mijn bericht.'};
  deliver({type:'turn.created',turn});
  if (!delayedTrack) {
    assert.equal(element.muted,true);
    assert.equal(track.enabled,false);
  }
  if (mode==='late') {
    deliver({type:'turn.created',turn:{role:'assistant',id:'direct'}});
    assert.equal(element.muted,false);
    assert.equal(track.enabled,true);
  }
  deliver({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
  if (mode==='pcm') {
    for(let i=0;i<2;i++) deliver({type:'turn.done',turn:{...turn,transcript:''}});
  }
  deliver({type:'turn.done',turn});
  return {pc, dc, track, queued, window, element, deliver, calls, signals, errors, chunks, urls, audio, now,
    interrupt:()=>deliver({type:'turn.created',turn:{...turn,id:'new'}}),
    headers:()=>releaseHeaders(), close:()=>controller.close(),
    send:s=>controller.enqueue(new TextEncoder().encode(s))};
}
const record=part=>JSON.stringify({turn_id:'u',...part})+'\n';

test('wall audio requests minimum receiver buffering without depending on browser support',t=>{
  const supported={jitterBufferTarget:null};
  const legacy={};
  const readOnly=Object.freeze({jitterBufferTarget:null});
  for (const receiver of [supported,legacy,readOnly]) {
    const w=wall('late',setTimeout,false,{},receiver);
    t.after(()=>w.pc.evaCloseCore());
    assert.equal(w.element.muted,true);
    assert.equal(w.track.enabled,false);
  }
  assert.equal(supported.jitterBufferTarget,0);
  assert.deepEqual(legacy,{});
  assert.equal(readOnly.jitterBufferTarget,null);
});

test('a late handoff mutes the boosted WebRTC element before playback and stale events cannot reopen it',async()=>{
  const w=wall('late');
  await tick();
  w.send(record({mp3:'AQI='}));
  await tick();
  w.deliver({type:'turn.created',turn:{role:'assistant',id:'direct'}});
  w.deliver({type:'output_transcript.added',turn_id:'direct',item:{text:'Ik zoek het op.'}});
  w.deliver({type:'turn.done',turn:{role:'assistant',id:'direct',transcript:'Ik zoek het op.'}});
  assert.equal(w.element.muted,true);
  assert.equal(w.track.enabled,false);
  assert.equal(w.element._evaBoostGraph.gain.gain.value,0);
  assert.equal(w.audio.length,1);
  w.send(record({done:true}));
  await tick();
  assert.equal(w.pc.evaDelivery.played_replies,1);
  assert.equal(w.element.muted,true);
  const next={role:'user',id:'next',transcript:'Waarom is de lucht blauw?'};
  w.deliver({type:'turn.created',turn:next});
  w.deliver({type:'turn.created',turn:{role:'assistant',id:'direct'}});
  assert.equal(w.element.muted,true);
  const answer={role:'assistant',id:'fresh',transcript:'Door verstrooiing.'};
  w.deliver({type:'turn.created',turn:answer});
  assert.equal(w.element.muted,false);
  assert.equal(w.track.enabled,true);
  assert.equal(w.element._evaBoostGraph.gain.gain.value,1);
  w.deliver({type:'turn.done',turn:next});
  w.deliver({type:'turn.done',turn:answer});
  assert.equal(w.calls.length,2);
  w.pc.evaCloseCore();
});

test('the first packet plays before EOF, split/coalesced lines preserve order, timing is first play',async t=>{
  const w=wall();
  t.after(()=>w.pc.evaCloseCore());
  await tick();
  assert.deepEqual(w.calls.map(c=>c.stream_audio),[true,true]);
  const first=record({mp3:'AQI='});
  w.send(first.slice(0,-2));
  await tick();
  assert.deepEqual(w.chunks,[]);
  w.now.ms=112;
  w.send(first.slice(-2));
  await tick();
  assert.deepEqual(w.chunks,[[1,2]]);
  assert.equal(w.track.enabled,false);
  assert.equal(w.pc.evaDelivery.played_replies,0);
  assert.equal(w.pc.evaTiming.play_ms,112);
  w.now.ms=402;
  w.send(record({mp3:'AwQ='})+record({mp3:'BQY='})+record({done:true}));
  w.close();
  await tick();
  assert.deepEqual(w.chunks,[[1,2],[3,4],[5,6]]);
  assert.equal(w.pc.evaDelivery.played_replies,1);
  assert.equal(w.pc.evaTiming.play_ms,112);
  assert.equal(w.audio.length,1);
  assert.deepEqual(w.urls,['blob:wall']);
  assert.deepEqual(w.errors,[]);
});

test('interruption cancels the reading before headers or during playout without repeating the action',async()=>{
  for (const mode of ['delayed','playing']) {
    const w=wall(mode);
    await tick();
    if (mode==='playing') { w.send(record({mp3:'AQI='})); await tick(); }
    w.interrupt();
    if (mode==='delayed') w.headers();
    await tick();
    assert.equal(w.signals[1].aborted,true);
    assert.equal(w.audio[0].paused,true);
    assert.equal(w.urls.length, mode==='delayed'?0:1);
    assert.equal(w.pc.evaDelivery.played_replies,0);
    assert.equal(w.calls.length,2);
    assert.deepEqual(w.errors,[]);
    w.pc.evaCloseCore();
  }
});

test('wrong turn, malformed data, empty or truncated speech fail closed and remain single-use',async()=>{
  for (const bad of [record({turn_id:'old',mp3:'AQI='}),record({mp3:'---'}),'invalid\n',
    record({done:true}),record({mp3:'AQI='}),record({mp3:'AQI='})+record({error:'failed'})]) {
    const w=wall();
    await tick();
    w.send(bad);
    w.close();
    await tick();
    assert.equal(w.calls.length,2);
    assert.equal(w.errors.length,1);
    assert.equal(w.pc.evaDelivery.played_replies,0);
    assert.deepEqual(w.urls,['blob:wall']);
    w.pc.evaCloseCore();
  }
});

test('older servers and displays without MPEG support keep single-file playback',async()=>{
  for (const mode of ['old','unsupported']) {
    const w=wall(mode);
    await tick();
    assert.deepEqual(w.calls.map(c=>!!c.stream_audio),[mode==='old',mode==='old']);
    assert.equal(w.audio[0].released,'data:audio/wav;base64,UklG');
    assert.equal(w.pc.evaDelivery.played_replies,1);
    assert.deepEqual(w.urls,[]);
    w.pc.evaCloseCore();
  }
});

test('a stalled packet stream releases the player and its fetch',async()=>{
  for (const delay of [12000,8000]) {
    const timers=new Map();
    const w=wall('stalled',(fn,ms)=>{timers.set(ms,fn);});
    await tick();
    if (delay===8000) { w.send(record({mp3:'AQI='})); await tick(); }
    timers.get(delay)();
    await tick();
    assert.equal(w.signals[1].aborted,true);
    assert.equal(w.pc.evaDelivery.played_replies,0);
    assert.deepEqual(w.urls,['blob:wall']);
    assert.equal(w.errors.length,1);
    w.pc.evaCloseCore();
  }
});


test('native speaker drains scheduled PCM once, after duplicate empty finals',async t=>{
  const w=wall('pcm');
  t.after(()=>w.pc.evaCloseCore());
  await tick();
  w.send(record({pcm24:Buffer.alloc(3840,1).toString('base64')}).repeat(5)+record({done:true}));
  await tick();
  assert.equal(w.queued.length,5);
  assert.equal(w.pc.evaDelivery.no_final,0);
  assert.equal(w.pc.evaDelivery.submitted,1);
  assert.equal(w.pc.evaDelivery.played_replies,0);
  assert.equal(w.audio.length,0);
  for(const [i,n] of w.queued.entries()) {
    assert.ok(Math.abs(n.when-(1+128/48000+i*0.08))<1e-6);
    n.onended();
  }
  await tick();
  assert.equal(w.pc.evaDelivery.played_replies,1);
  assert.equal(w.pc.evaTiming.playback_code,5);
  assert.equal(w.calls.length,2);
});

for (const [header,ms,count,delay] of [
  [undefined,80,1,85], ['bogus',80,1,85], ['40',20,1,45], ['40',40,1,45],
  ['40',40,2,5], [undefined,80,2,5], ['40',40,3,128/48],
]) test('PCM lead accounts for the received opening only: '+[header,ms,count],async t=>{
  const w=wall('pcm',setTimeout,false,{},null,header);
  t.after(()=>w.pc.evaCloseCore());
  await tick();
  const block=record({pcm24:Buffer.alloc(ms*48,1).toString('base64')});
  w.send(block.repeat(count));
  await tick();
  assert.equal(w.queued.length,count);
  assert.ok(Math.abs(w.queued[0].when-1-delay/1000)<1e-6);
  w.send(block+record({done:true}));
  await tick();
  assert.equal(w.queued.length,count+1);
  for (const [i,n] of w.queued.entries()) {
    assert.ok(Math.abs(n.when-w.queued[0].when-ms*i/1000)<1e-6);
    n.onended();
  }
  await tick();
  assert.equal(w.pc.evaDelivery.played_replies,1);
});

test('core audio plays before the first incoming track, once, and measures rendered samples',async t=>{
  const w=wall('pcm',setTimeout,true);
  t.after(()=>w.pc.evaCloseCore());
  await tick();
  w.send(record({pcm24:Buffer.alloc(3840,1).toString('base64')})+record({done:true}));
  await tick();
  assert.equal(w.queued.length,1);
  assert.equal(w.pc.evaTiming.play_ms,undefined);
  w.now.ms=330;
  w.queued[0].onended();
  await tick();
  assert.equal(w.pc.evaTiming.play_ms,330);
  assert.equal(w.pc.evaDelivery.played_replies,1);
  assert.equal(w.calls.length,2);
});

test('silent samples cannot confirm a spoken reply',async t=>{
  const w=wall('pcm');
  t.after(()=>w.pc.evaCloseCore());
  await tick();
  w.send(record({pcm24:Buffer.alloc(3840).toString('base64')})+record({done:true}));
  await tick();
  w.queued[0].onended();
  await tick();
  assert.equal(w.pc.evaDelivery.played_replies,0);
  assert.equal(w.pc.evaTiming.play_ms,undefined);
  assert.notEqual(w.pc.evaTiming.playback_code,5);
});

test('a guest answer survives the initial guest flag update but stops on a new audience',async t=>{
  const w=wall('pcm',setTimeout,false,{guest_reply:true});
  t.after(()=>w.pc.evaCloseCore());
  await tick();
  w.send(record({pcm24:Buffer.alloc(3840,1).toString('base64')}));
  await tick();
  w.window.evaWallPrivate=true;
  await new Promise(resolve=>setTimeout(resolve,140));
  assert.equal(w.signals[1].aborted,false);
  w.window.evaWallPrivate=false;
  await new Promise(resolve=>setTimeout(resolve,140));
  assert.equal(w.signals[1].aborted,true);
  assert.equal(w.pc.evaTiming.playback_code,7);
});

test('a verified public fact keeps playing PCM across a guest switch',async t=>{
  const w=wall('pcm',setTimeout,false,{public_fact:true});
  t.after(()=>w.pc.evaCloseCore());
  const block=record({pcm24:Buffer.alloc(3840,1).toString('base64')});
  await tick();
  w.send(block);
  await tick();
  assert.equal(w.queued.length,1);
  w.window.evaWallPrivate=true;
  await new Promise(resolve=>setTimeout(resolve,140));
  assert.equal(w.signals[1].aborted,false);
  assert.ok(!w.queued[0].stopped);
  w.send(block+record({done:true}));
  await tick();
  assert.equal(w.queued.length,2);
  assert.equal(w.pc.evaDelivery.played_replies,0);
  for (const n of w.queued) n.onended();
  await tick();
  assert.equal(w.pc.evaDelivery.played_replies,1);
  assert.equal(w.pc.evaTiming.playback_code,5);
  assert.equal(w.calls.length,2);
  assert.deepEqual(w.errors,[]);
});

for (const queued of [false,true]) {
  test('session.closed retires the wall before transport closure '+(queued?'during PCM':'during a request'),async t=>{
    const w=wall('pcm',setTimeout,false,{public_fact:true});
    t.after(()=>w.pc.evaCloseCore());
    let closes=0;
    w.dc.close=()=>{closes++; w.dc.readyState='closing';};
    if (queued) {
      await tick();
      w.send(record({pcm24:'AQI='}).repeat(3));
      await tick();
      assert.equal(w.queued.length,3);
    }
    const before=w.calls.length;
    w.deliver({type:'session.closed'});
    await tick();
    assert.equal(w.calls.length,before);
    assert.ok(w.queued.every(n=>n.stopped));
    assert.ok(w.signals.every(s=>s.aborted));
    w.deliver({type:'session.closed'});
    w.interrupt();
    w.deliver({type:'turn.done',turn:{role:'user',id:'new',transcript:'Late vraag.'}});
    w.deliver({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h2',user_bidi_turn_id:'new'}});
    await tick();
    assert.equal(closes,1);
    assert.equal(w.calls.length,before);
    assert.equal(w.pc.evaDelivery.played_replies,0);
    assert.deepEqual(w.errors,[]);
  });
}

test('native interruption, privacy change or wrong turn cuts all queued speech',async()=>{
  for (const kind of ['interrupt','guest','stale','wrong']) {
    const w=wall('pcm');
    await tick();
    w.send(record({pcm24:'AQI='}).repeat(3));
    await tick();
    const timing=w.pc.evaTiming;
    if (kind==='interrupt') {
      Object.assign(timing,{first_onset_ms:1540,first_uplink_ms:285,play_ms:1420});
      w.interrupt();
      assert.equal(w.pc.evaTiming.first_onset_ms,1540);
      assert.equal(w.pc.evaTiming.first_uplink_ms,285);
      assert.equal(w.pc.evaTiming.play_ms,undefined);
    }
    if (kind==='stale') { w.pc.signalingState='closed'; await new Promise(resolve=>setTimeout(resolve,140)); }
    if (kind==='guest') { w.window.evaWallPrivate=true; await new Promise(resolve=>setTimeout(resolve,140)); }
    if (kind==='wrong') w.send(record({turn_id:'old',pcm24:'AQI='}));
    await tick();
    if (kind!=='wrong') assert.equal(timing.playback_code,kind==='guest'?7:6);
    assert.equal(w.queued.length,3);
    assert.ok(w.queued.every(n=>n.stopped));
    assert.equal(w.pc.evaDelivery.played_replies,0);
    assert.equal(w.signals[1].aborted,true);
    assert.equal(w.calls.length,2);
    w.pc.evaCloseCore();
  }
});
