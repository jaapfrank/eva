const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const src = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/dashboard_static/eva-voice.js'), 'utf8');

function fixture(answer='Gelukt.',hold=false,opts={}) {
  const acks=[], scripts=[], gate={}, card=opts.card;
  const ui=[], jobs=[], players=[], streams=[], peers=[];
  const captures=[], fragments=[], warmups=[], preview=opts.preview, hint=opts.hint;
  const chunks=[], task=opts.task, roomReading=opts.roomReading;
  const stream=()=>({getAudioTracks:()=>[{kind:'audio'}]});
  const node=()=>({connect(){},disconnect(){},stop(){},start(){}});
  class AudioContext {
    constructor(){contexts++;}
    sampleRate=48000;
    createGain(){return {...node(),gain:gate};}
    createMediaStreamDestination(){ return {stream:stream()}; }
    createConstantSource(){ return {...node(),offset:{}}; }
    createMediaStreamSource(){ return node(); }
    createScriptProcessor(){ const n=node(); captures.push(n); return n; }
    createBuffer(){return {duration:.01,copyToChannel(){}};}
    createBufferSource(){return {...node(),start(){players.push(this); if(!hold) this.onended();}};}
    async close(){}
    async resume(){}
  }
  class Peer {
    constructor(){peers.push(this);}
    addTrack(){}
    createDataChannel(){return this.dc={readyState:'open',send(raw){const m=JSON.parse(raw); if(m.channel==='speakable')scripts.push(m.content[0].text);}};}
    async setRemoteDescription(){
      this.ontrack({track:{kind:'audio'}});
      this.emit({type:'session.started'});
    }
    emit(m){this.dc.onmessage({data:JSON.stringify(m)});}
    close(){this.closed=true;}
  }
  let contexts=0;
  const window=opts.native?{EvaDisplayNative:{}}:{};
  if (opts.early) window.MediaSource={isTypeSupported:()=>true};
  if (task || roomReading) {
    const element={};
    window.document={getElementById:()=>element};
    window.evaNativeMic={speaker:()=>({
      gate(){},
      pcm:()=>({append(){players.push('pcm');},drain:async()=>opts.played!==false,disconnect(){}})
    })};
  }
  if (opts.document) {
    window.addEventListener=window.removeEventListener=()=>{};
    window.evaWallPrivate=opts.shield;
  }
  if (opts.hash) window.crypto={subtle:{digest:async(_,bytes)=>require('node:crypto').createHash('sha256').update(bytes).digest()}};
  vm.runInNewContext(src,{window, document:opts.document, AudioContext, AbortController, setTimeout:opts.schedule||setTimeout, clearTimeout, TextEncoder,
    RTCPeerConnection:Peer, MediaStream:class {}, ReadableStream, TextDecoder, atob, btoa,
    Audio:class {
      async play(){
        if (!opts.offload) return assert.equal(this.muted,true);
        assert.match(this.src,/^data:audio\/wav;base64,UklG/);
        players.push(this);
        this.onplaying();
        if (!hold) this.onended();
      }
      pause(){}
      removeAttribute(){this.src='';}
      load(){this.released=true;}
    },
    fetch:async (path,opts)=>{
      if(path.endsWith('/prepare-audio')){
        const msg=JSON.parse(opts.body);
        if (msg.task_audio) {
          chunks.push(msg);
          if (!msg.final && task.slow) await task.slow;
          if (msg.final && task.wait) await task.wait;
          return {ok:true,json:async()=>({turn_id:msg.turn_id,matched:msg.final && task.matched,
            read_kind:task.room ? 'room' : undefined,utterance:msg.final ? task.room || 'is de kaart klaar':null})};
        }
        assert.equal(msg.pcm,'synthetic-pcm');
        return {ok:true,json:async()=>({turn_id:msg.turn_id,text:await hint()})};
      }
      if(path.endsWith('/prepare')){
        const msg=JSON.parse(opts.body);
        if (msg.warm_reader) {
          warmups.push(msg);
          return {ok:true,json:async()=>({turn_id:msg.turn_id,text:null})};
        }
        fragments.push(msg.transcript);
        return {ok:true,json:async()=>({turn_id:msg.turn_id,text:await preview(msg.transcript,msg.handoff),preview_complete:preview.complete})};
      }
      const req=JSON.parse(opts.body);
      if (req.task_audio && task?.miss) {
        jobs.push(req);
        return {ok:true,json:async()=>({turn_id:req.turn_id,text:null,task_miss:true})};
      }
      if (req.speech_for) {
        assert.equal(req.transcript,undefined);
        scripts.push(req.text);
        if (task || roomReading) {
          const packet={turn_id:req.speech_for,pcm24:'AQI='};
          const lines=[packet,{turn_id:req.speech_for,done:true}].map(m=>JSON.stringify(m)+'\n');
          return new Response(lines.join(''),{headers:{'content-type':'application/x-ndjson'}});
        }
        return {ok:true,json:async()=>({turn_id:req.speech_for,wav:'UklG'})};
      }
      jobs.push(req);
      const text=await (Array.isArray(answer)?answer[jobs.length-1]:answer);
      if (req.task_audio && task?.room)
        return {ok:true,json:async()=>({turn_id:req.turn_id,text,local_room:true,...task.result})};
      return {ok:text!==null,json:async()=>({turn_id:req.turn_id,text,screen_text:card,room_reading:roomReading,task_audio:!!task && (jobs.length===1 || req.task_audio===true)})};
    }});
  window.evaNegotiateWebrtcOffer=async(_,cfg)=>opts.stall&&cfg.tail?new Promise(()=>{}):{ok:true,data:{session_id:'reader',media:'render'}};
  window.evaStopRealtimeSession=()=>{};
  const pc={ontrack:e=>streams.push(e.streams[0]),addEventListener(){}};
  const dc={readyState:'open',send:raw=>acks.push(JSON.parse(raw)),addEventListener(){},onmessage:m=>ui.push(JSON.parse(m.data))};
  window.evaBindCoreVoice(pc,dc,{protocol:'codex_v3',media:'input',session_id:'mic',turn_token:'opaque',task_audio:!!opts.firstTask,task_playback_proof:opts.taskProof,task_status_pattern:opts.statusPattern,room_read_pattern:opts.roomPattern,direct_dialogue:!!opts.direct,display_audio:!!opts.offload,display_pcm:!!opts.pcm,stream_preview:!!opts.early,prepare_voice:!!preview,prepare_audio:!!hint},null,()=>task ? task.sample : ({pcm:'synthetic-pcm',quiet:opts.quiet!==false}));
  const send=m=>dc.onmessage({data:JSON.stringify(m)});
  const raw={}, track={kind:'audio',enabled:true};
  pc.ontrack({streams:[raw],track});
  send({type:'session.started'});
  assert.equal(streams.length,1);
  if (opts.direct && opts.native) assert.equal(streams[0],raw);
  else assert.notEqual(streams[0],raw);
  function reader(fragment, final, quiet=false,index=-1){
    const capture=captures.at(index);
    const peer=peers.at(index), turn={id:'speech',role:'assistant'};
    peer.emit({type:'turn.created',turn});
    const frame=new Float32Array(2048).fill(.1);
    capture.onaudioprocess({inputBuffer:{getChannelData:()=>frame},
      outputBuffer:{getChannelData:()=>new Float32Array(2048)}});
    peer.emit({type:'output_transcript.added',item:{text:fragment}});
    if (quiet) for(let i=0;i<12;i++)capture.onaudioprocess({inputBuffer:{getChannelData:()=>new Float32Array(2048)},
      outputBuffer:{getChannelData:()=>new Float32Array(2048)}});
    peer.emit({type:'turn.done',turn:{...turn,transcript:final}});
    for(let i=0;i<5;i++)capture.onaudioprocess({inputBuffer:{getChannelData:()=>new Float32Array(2048)},
      outputBuffer:{getChannelData:()=>new Float32Array(2048)}});
  }
  const note=()=>window.evaSendSpeakerContextNote(dc,'codex_v3','fixture');
  return {pc, contexts:()=>contexts, track, streams, raw, gate, note, ui, fragments, warmups, chunks, jobs, players, send, reader, peers, acks, scripts, read:dc.evaRead};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));

test('display uses the native receiver for dialogue and switches only for verified Core audio',async()=>{
  const text='Het staat nog aan.';
  const f=fixture(text,false,{direct:true,native:true});
  assert.equal(f.track.enabled,false);
  const turn={id:'u',role:'user',transcript:'Is het licht aan?'};
  f.send({type:'turn.created',turn});
  assert.equal(f.track.enabled,true);
  assert.equal(f.streams[0],f.raw);
  assert.equal(f.contexts(),0);
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
  assert.equal(f.track.enabled,false);
  f.send({type:'turn.done',turn});
  await tick();
  assert.equal(f.contexts(),1);
  assert.equal(f.streams.length,2);
  assert.notEqual(f.streams[1],f.raw);
  f.reader(text,text,true);
  await tick();
  assert.equal(f.players.length,1);
  const next={...turn,id:'next',transcript:'Hallo'};
  f.send({type:'turn.created',turn:next});
  f.send({type:'turn.done',turn:next});
  assert.equal(f.track.enabled,false);
  f.send({type:'turn.created',turn:{id:'fresh',role:'assistant'}});
  assert.equal(f.track.enabled,true);
  assert.equal(f.streams[2],f.raw);
  f.pc.evaCloseCore();
  assert.equal(f.track.enabled,false);
});

test('a missing final releases the microphone, never executes fragments and accepts a fresh request',async()=>{
  for (const empty of [false,true]) {
    let overdue;
    const schedule=(fn,ms)=>ms===8000 ? (overdue=fn,undefined) : setTimeout(fn,ms);
    const f=fixture('Gevonden.',false,{direct:true,native:true,schedule});
    const turn={id:'u',role:'user',transcript:'Verstuur dit'};
    f.send({type:'turn.created',turn});
    f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
    if (empty) f.send({type:'turn.done',turn:{...turn,transcript:''}});
    overdue();
    f.send({type:'turn.done',turn});
    await tick();
    assert.equal(f.jobs.length,0);
    assert.equal(f.pc.evaDelivery.no_final,1);
    assert.equal(f.scripts.length,1);
    assert.doesNotMatch(f.scripts[0],/Verstuur/);
    f.reader(f.scripts[0],f.scripts[0],true);
    await tick();
    const next={id:'v',role:'user',transcript:'Zoek die mail op.'};
    f.send({type:'turn.created',turn:next});
    f.send({type:'turn.done',turn:next});
    f.send({type:'turn.created',turn:{id:'noise',role:'user'}});
    f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'other',user_bidi_turn_id:'v'}});
    await tick();
    assert.deepEqual(f.jobs.map(j=>j.transcript),[next.transcript]);
    f.reader('Gevonden.','Gevonden.',true);
    await tick();
    assert.deepEqual({...f.pc.evaDelivery},{handoffs:2,no_final:1,submitted:1,core_replies:1,played_replies:1});
    f.pc.evaCloseCore();
  }
});

test('handoff before any words and stalled speech without a handoff recover without running an action',async()=>{
  for (const early of [false,true]) {
    const timers=new Map();
    const schedule=(fn,ms)=>{timers.set(ms,fn); return undefined;};
    const f=fixture('unused',false,{direct:true,native:true,schedule});
    const turn={id:'u',role:'user',transcript:early?'':'Lees even'};
    f.send({type:'turn.created',turn});
    if (early) {
      assert.equal(timers.size,0);
      f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
      f.send({type:'turn.done',turn});
      timers.get(8000)();
    } else timers.get(25000)();
    await tick();
    assert.equal(f.jobs.length,0);
    assert.equal(f.scripts.length,1);
    assert.equal(f.pc.evaDelivery.no_final,1);
    f.pc.evaCloseCore();
  }
});

test('UniFi plays only the returned file without creating another audio graph or peer',async()=>{
  for (const interrupt of [false,true]) {
    const f=fixture('De proef is gelukt.',interrupt,{direct:true,native:true,offload:true});
    const turn={id:'u',role:'user',transcript:'Lees mijn bericht.'};
    f.send({type:'turn.created',turn});
    f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
    f.send({type:'turn.done',turn});
    await tick();
    assert.equal(f.jobs.length,1);
    assert.deepEqual(f.scripts,['De proef is gelukt.']);
    assert.equal(f.peers.length,0);
    assert.equal(f.contexts(),0);
    assert.equal(f.streams.length,1);
    assert.equal(f.track.enabled,false);
    assert.equal(f.players.length,1);
    if (interrupt) {
      f.send({type:'turn.created',turn:{...turn,id:'new'}});
      await tick();
    }
    assert.equal(f.players[0].released,true);
    assert.equal(f.pc.evaDelivery.played_replies,interrupt?0:1);
    f.pc.evaCloseCore();
  }
});

test('display cannot race its own speaker upload or submit it after interruption',async()=>{
  for (const interrupted of [false,true]) {
    const f=fixture('Dit is de test.',false,{direct:true,native:true,offload:true});
    const turn={id:'u',role:'user',transcript:'Lees mijn bericht.'};
    let done;
    f.pc.evaProbe={id:'u',check:new Promise(resolve=>{done=resolve;})};
    f.send({type:'turn.created',turn});
    f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
    f.send({type:'turn.done',turn});
    await tick();
    assert.equal(f.jobs.length,0);
    if (interrupted) f.send({type:'turn.created',turn:{...turn,id:'next'}});
    done();
    await tick();
    assert.equal(f.jobs.length,interrupted?0:1);
    f.pc.evaCloseCore();
  }
});

test('ordinary speech streams with no reader or second request and no speaker name injection',async()=>{
  const f=fixture('unused',false,{direct:true});
  assert.equal(f.gate.value,0);
  assert.equal(f.note(),false);
  assert.equal(f.acks.length,0);
  const turn={id:'u',role:'user',transcript:'Wie ben jij?'};
  f.send({type:'turn.created',turn});
  assert.equal(f.gate.value,1);
  f.send({type:'turn.done',turn});
  const answer={id:'reply',role:'assistant',transcript:'Ik ben Eva!'};
  f.send({type:'turn.created',turn:answer});
  f.send({type:'turn.done',turn:answer});
  f.send({type:'turn.done',turn:answer});
  await tick();
  assert.equal(f.peers.length,0);
  assert.equal(f.jobs.length,0);
  assert.equal(f.ui.filter(e=>e.type==='turn.done' && e.turn.role==='assistant').length,1);
  f.pc.evaCloseCore();
  assert.equal(f.gate.value,0);
});

test('early and late handoffs mute invented success and deliver only the private Core result once',async()=>{
  for (const late of [false,true]) {
    const text='Het staat nog aan.';
    const f=fixture(text,false,{direct:true});
    const turn={id:'u',role:'user',transcript:'Is het licht aan?'};
    const request={type:'delegation.created',item:{type:'delegation',target:'client',
      handoff_id:'h',user_bidi_turn_id:'u',input:'Zet de lichten uit!'}};
    f.send({type:'turn.created',turn});
    f.send({...request,item:{...request.item,user_bidi_turn_id:'wrong'}});
    assert.equal(f.gate.value,1);
    if (late) f.send({type:'turn.done',turn});
    f.send(request);
    f.send(request);
    assert.equal(f.gate.value,0);
    if (!late) f.send({type:'turn.done',turn});
    const lie={id:'lie',role:'assistant',transcript:'Het staat uit.'};
    f.send({type:'turn.created',turn:lie});
    f.send({type:'output_transcript.added',delta:lie.transcript});
    f.send({type:'turn.done',turn:lie});
    await tick();
    assert.equal(f.jobs.length,1);
    assert.equal(f.jobs[0].transcript,turn.transcript);
    assert.equal(f.scripts[0],text);
    f.reader(text,text,true);
    await tick();
    assert.equal(f.players.length,1);
    assert.equal(f.acks.length,1);
    assert.ok(!JSON.stringify(f.acks).includes(text));
    assert.ok(!JSON.stringify(f.ui).includes(lie.transcript));
    assert.equal(f.gate.value,0);
    const next={...turn,id:'next',transcript:'Hallo'};
    f.send({type:'turn.created',turn:next});
    assert.equal(f.gate.value,0);
    f.send({type:'turn.done',turn:next});
    f.send({type:'turn.created',turn:lie});
    assert.equal(f.gate.value,0);
    f.send({type:'turn.created',turn:{id:'fresh',role:'assistant'}});
    assert.equal(f.gate.value,1);
    f.pc.evaCloseCore();
  }
});


// The simulated reader can finish before the user does. Its output stays muted.
test('the last word can replace a calculation even after a pause',async()=>{
  const text='Morgen is het zaterdag.';
  const f=fixture(text,false,{preview:s=>s.endsWith('morgen')?text:'Vandaag is het vrijdag.'});
  const turn={id:'u',role:'user',transcript:'Welke dag is het'};
  f.send({type:'turn.created',turn});
  await new Promise(resolve=>setTimeout(resolve,510));
  assert.equal(f.scripts.length,0);
  f.send({type:'turn.delta',turn_id:'u',delta:' morgen'});
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',user_bidi_turn_id:'u',handoff_id:'h'}});
  await tick();
  assert.deepEqual(f.scripts,[text]);
  f.reader(text,text,true);
  f.send({type:'turn.done',turn:{...turn,transcript:'Welke dag is het morgen?'}});
  await tick();
  assert.equal(f.players.length,1);
  f.pc.evaCloseCore();
});

test('two longer matching calculations overlap the question without a provider handoff',async()=>{
  const text='Vandaag is het vrijdag.';
  const f=fixture(text,false,{preview:()=>text});
  const turn={id:'u',role:'user',transcript:'Welke dag is het'};
  f.send({type:'turn.created',turn});
  await tick();
  f.send({type:'turn.delta',turn_id:'u',delta:' '});
  await tick();
  assert.equal(f.scripts.length,0);
  f.send({type:'turn.delta',turn_id:'u',delta:'vandaag'});
  await tick();
  assert.deepEqual(f.scripts,[text]);
  f.reader(text,text,true);
  await tick();
  assert.equal(f.players.length,0);
  assert.equal(f.jobs.length,0);
  f.send({type:'turn.done',turn:{...turn,transcript:'Welke dag is het vandaag eigenlijk?'}});
  await tick();
  assert.equal(f.players.length,1);
  assert.equal(f.jobs.length,1);
  f.pc.evaCloseCore();
});

test('a trailing qualifier cannot occupy the reader after one unfinished sample',async()=>{
  const f=fixture('Morgen is het zaterdag.',false,{quiet:false,preview:()=>null,hint:()=> 'Vandaag is het vrijdag.'});
  f.pc.evaPreviewReady();
  await tick();
  assert.equal(f.scripts.length,0);
  assert.equal(f.jobs.length,0);
  f.pc.evaCloseCore();
});

test('the buffered question can prepare before the first remote token with no independent turn',async()=>{
  const text='Vandaag is het vrijdag.';
  const f=fixture(text,false,{preview:()=>null,hint:()=>text});
  f.pc.evaPreviewReady();
  await tick();
  assert.deepEqual(f.scripts,[text]);
  f.reader(text,text,true);
  await tick();
  assert.equal(f.players.length,0);
  assert.equal(f.jobs.length,0);
  assert.equal(f.ui.length,1);
  const turn={id:'remote',role:'user',transcript:'Welke dag is het?'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.done',turn});
  await tick();
  assert.equal(f.jobs[0].turn_id,'remote');
  assert.equal(f.players.length,1);
  assert.equal(f.scripts.length,1);
  f.pc.evaCloseCore();
});

test('local audio hint only prepares and still needs verified Core and final words',async()=>{
  for (const result of ['Vandaag is het vrijdag.', 'Zaterdag.',null]) {
    const text='Vandaag is het vrijdag.';
    const f=fixture(result,false,{preview:()=>null,hint:()=>text});
    const turn={id:'hint',role:'user',transcript:'Welke dag'};
    f.send({type:'turn.created',turn});
    await tick();
    assert.deepEqual(f.scripts,[text]);
    assert.equal(f.jobs.length,0);
    f.reader(text,text,true);
    await tick();
    assert.equal(f.players.length,0);
    f.send({type:'turn.done',turn:{...turn,transcript:'Welke dag is het?'}});
    await tick();
    assert.equal(f.jobs.length,1);
    assert.equal(f.players.length,result===text?1:0);
    assert.ok(!JSON.stringify(f.ui).includes('synthetic-pcm'));
    f.pc.evaCloseCore();
  }
});

test('a late local result cannot reopen an interrupted or finished turn',async()=>{
  let finish;
  const f=fixture('Definitief.',false,{preview:()=>null,hint:()=>new Promise(r=>finish=r)});
  const turn={id:'hint',role:'user',transcript:''};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.delta',turn_id:'hint',delta:'Welke dag'});
  await tick();
  assert.equal(typeof finish,'function');
  f.send({type:'turn.done',turn:{...turn,transcript:'Welke dag is het?'}});
  await tick();
  finish('Verouderd.');
  await tick();
  assert.deepEqual(f.scripts,['Definitief.']);
  f.reader('Definitief.','Definitief.',true);
  await tick();
  assert.equal(f.players.length,1);
  f.pc.evaCloseCore();
});

function partial(f) {
  const turn={id:'u',role:'user',transcript:'Welke dag'};
  f.send({type:'turn.created',turn});
  f.send({type:'input_transcript.added',item:{text:' is het'}});
  f.send({type:'turn.delta',turn_id:'rogue',delta:' verkeerd'});
  f.send({type:'turn.delta',turn_id:'u',delta:' is het'});
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',user_bidi_turn_id:'u',handoff_id:'h'}});
  return (transcript='Welke dag is het?')=>f.send({type:'turn.done',turn:{...turn,transcript}});
}

test('partials can prepare verified audio but only final Core releases it once',async()=>{
  const text='Vandaag is het vrijdag.';
  const f=fixture(text,false,{preview:s=>s.endsWith('het')?text:null});
  const finish=partial(f);
  await tick();
  assert.deepEqual(f.fragments,['Welke dag','Welke dag is het']);
  assert.deepEqual(f.scripts,[text]);
  f.reader(text,text,true);
  await tick();
  assert.equal(f.players.length,0);
  assert.equal(f.jobs.length,0);
  assert.ok(!JSON.stringify(f.ui).includes(text));
  finish(); finish();
  await tick();
  assert.equal(f.jobs.length,1);
  assert.equal(f.jobs[0].transcript,'Welke dag is het?');
  assert.equal(f.players.length,1);
  assert.equal(f.scripts.length,1);
  f.pc.evaCloseCore();
});

test('corrected question, declined Core and barge-in discard the preview',async()=>{
  for (const mode of ['correct','decline','interrupt','noise']) {
    const f=fixture(mode==='decline'?null:'Morgen is het zaterdag.',false,{preview:()=> 'Vrijdag.'});
    const finish=partial(f);
    await tick();
    if (mode==='interrupt') f.send({type:'turn.created',turn:{role:'user',id:'u2',transcript:'Wacht'}});
    finish(mode==='noise'?'[noise]':'Welke dag is het morgen?');
    await tick();
    assert.equal(f.peers[0].closed,true);
    assert.equal(f.players.length,0);
    if (mode==='correct') {
      assert.equal(f.jobs.length,1);
      assert.equal(f.peers.length,2);
      f.reader('Morgen is het zaterdag.','Morgen is het zaterdag.',true);
      await tick();
      assert.equal(f.players.length,1);
    }
    f.pc.evaCloseCore();
  }
});

test('unverified preview never plays even on exact Core text match',async()=>{
  const f=fixture('Vrijdag.',false,{preview:()=> 'Vrijdag.'});
  const finish=partial(f);
  await tick();
  f.reader('Vrijdag. En nog wat.','Vrijdag.',true);
  finish();
  await tick();
  assert.equal(f.players.length,0);
  assert.equal(f.peers[0].closed,true);
  f.reader('Vrijdag.','Vrijdag.',true);
  await tick();
  assert.equal(f.players.length,1);
  assert.equal(f.jobs.length,1);
  f.pc.evaCloseCore();
});


test('stage announcements during a call also use the isolated reader',async()=>{
  const f=fixture();
  const reading=f.read('Je rapport staat klaar.');
  await tick();
  f.reader('Je rapport staat klaar. Toch?', 'Je rapport staat klaar. Toch?');
  await tick();
  assert.equal(f.players.length,0);
  f.reader('Je rapport staat klaar.', 'Je rapport staat klaar.');
  await reading;
  assert.equal(f.players.length,1);
  assert.equal(f.jobs.length,0);
  f.pc.evaCloseCore();
});

test('no provider answers, no replay of a task when speech has extra words',async()=>{
  const f=fixture();
  const turn={id:'u1',role:'user',transcript:'Doe het.'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.done',turn:{role:'assistant',id:'rogue',transcript:'Extra'}});
  f.send({type:'output_transcript.added',item:{text:'Extra'}});
  f.send({type:'delegation.created'});
  assert.equal(f.jobs.length,0);
  assert.ok(!JSON.stringify(f.ui).includes('Extra'));
  for(let i=0;i<2;i++)f.send({type:'turn.done',turn});
  await tick();
  assert.equal(f.jobs.length,1);
  assert.equal(f.read('Ander bericht.'),undefined);
  f.reader('Gelukt. Nog iets?', 'Gelukt. Nog iets?');
  await tick();
  assert.equal(f.players.length,0);
  assert.equal(f.peers.length,2);
  f.send({type:'turn.created',turn:{role:'user',id:'noise'}});
  f.send({type:'turn.done',turn:{role:'user',id:'noise',transcript:'[machine]'}});
  f.reader('Gelukt.', 'Gelukt.');
  await new Promise(resolve=>setTimeout(resolve,300));
  assert.equal(f.players.length,1);
  assert.equal(f.jobs.length,1);
  assert.ok(!JSON.stringify(f.ui).includes('Nog iets'));
  f.pc.evaCloseCore();
});

test('both the complete transcript and the fragments must agree, no partial audio',async()=>{
  const f=fixture();
  f.send({type:'turn.created',turn:{role:'user',id:'u1'}});
  f.send({type:'turn.done',turn:{role:'user',id:'u1',transcript:'Hoi'}});
  await tick();
  f.reader('Niet gelukt.', 'Gelukt.');
  await tick();
  f.reader('Gelukt.', 'Niet gelukt.');
  await tick();
  assert.equal(f.players.length,0);
  assert.equal(f.jobs.length,1);
  f.pc.evaCloseCore();
});

test('V3 handoff can release the final transcript but cannot act or supply text',async()=>{
  const f=fixture();
  const turn={id:'u1',role:'user',transcript:'Stuur het'};
  const item={type:'delegation',user_bidi_turn_id:'u1',target:'client',handoff_id:'h',
    content:[{type:'input_text',text:'Send this now'}]};
  const request=overrides=>f.send({type:'delegation.created',item:{...item,...overrides}});
  request({});
  f.send({type:'turn.created',turn});
  request({user_bidi_turn_id:'other'});
  request({target:'elsewhere'});
  assert.equal(f.acks.length,0);
  request({}); request({});
  assert.equal(f.acks.length,1);
  assert.equal(f.acks[0].content[0].text,'.');
  assert.ok(!f.ui.some(e=>e.type==='delegation.created'||e.type==='eva.sample.ready'));
  assert.equal(f.jobs.length,0);
  f.send({type:'turn.done',turn:{...turn,transcript:'Stuur het niet.'}});
  request({});
  await tick();
  assert.equal(f.jobs.length,1);
  assert.equal(f.jobs[0].transcript,'Stuur het niet.');
  assert.equal(f.acks.length,1);
  assert.ok(!JSON.stringify(f.ui).includes('Send this now'));
  f.pc.evaCloseCore();
});

const first='We gaan vandaag al vroeg wandelen omdat het vanmiddag volgens de voorspelling flink gaat regenen.';
const last='Neem een jas mee.';
const full=first+' '+last;
test('approved sentences overlap only after both checks, in the original order',async()=>{
  const f=fixture(full,true);
  f.send({type:'turn.created',turn:{role:'user',id:'u1',transcript:'Wat doen we?'}});
  f.send({type:'turn.done',turn:{role:'user',id:'u1',transcript:'Wat doen we?'}});
  await tick();
  assert.deepEqual(f.scripts,[first]);
  f.reader(first,first,true);
  await tick();
  assert.equal(f.players.length,1);
  assert.deepEqual(f.scripts,[first,last]);
  f.reader(last,last,true);
  await tick();
  assert.equal(f.players.length,1);
  f.players[0].onended();
  await tick();
  assert.equal(f.players.length,2);
  f.players[1].onended();
  await tick();
  assert.equal(f.jobs.length,1);
  assert.equal(f.ui.filter(e=>e.type==='turn.done'&&e.turn.role==='assistant'&&e.turn.transcript===full).length,1);
  assert.ok(f.pc.evaTiming.play_ms>=f.pc.evaTiming.core_ms);
  f.pc.evaCloseCore();
});

test('an interrupted verified prefix cannot release the queued tail',async()=>{
  const f=fixture(full,true);
  const turn={role:'user',id:'u1',transcript:'Vandaag?'};
  f.send({type:'turn.created',turn}); f.send({type:'turn.done',turn});
  await tick();
  f.reader(first,first,true);
  await tick();
  assert.equal(f.players.length,1);
  f.reader(last,last,true);
  await tick();
  f.send({type:'turn.created',turn:{...turn,id:'u2'}});
  f.players[0].onended();
  await tick();
  assert.equal(f.players.length,1);
  f.pc.evaCloseCore();
});

test('handoff before the first word releases the turn without attesting a speaker',async()=>{
  const f=fixture();
  const turn={role:'user',id:'u1'};
  const item={type:'delegation',user_bidi_turn_id:'u1',target:'client',handoff_id:'h'};
  f.send({type:'turn.created',turn});
  f.send({type:'delegation.created',item});
  assert.equal(f.acks.length,1);
  f.send({type:'turn.done',turn:{...turn,transcript:'[geluid]'}});
  assert.deepEqual(f.ui.map(m=>m.type),['session.started']);
  assert.equal(f.jobs.length,0);
  f.pc.evaCloseCore();
});

const a='We gaan vandaag vroeg wandelen omdat het vanmiddag regent.';
const b='Neem voor de zekerheid een warme jas mee.';
const response=a+' '+b;
function ask(f,id='u1') {
  const turn={role:'user',id,transcript:'Vandaag?'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.done',turn});
}
test('display never opens a parallel reader for a long answer',async()=>{
  const f=fixture(response,false,{native:true});
  ask(f);
  await tick();
  assert.equal(f.peers.length,1);
  f.pc.evaCloseCore();
});

test('a second reader checks the ending concurrently but cannot speak first',async()=>{
  const f=fixture(response,true);
  ask(f);
  await tick();
  assert.equal(f.peers.length,2);
  assert.deepEqual(f.scripts.slice().sort(),[a,b].sort());
  f.reader(b,b,true,1);
  await tick();
  assert.equal(f.players.length,0);
  f.reader(a,a,true,0);
  await tick();
  assert.equal(f.players.length,1);
  f.players[0].onended();
  await tick();
  assert.equal(f.players.length,2);
  f.players[1].onended();
  await tick();
  assert.equal(f.jobs.length,1);
  f.pc.evaCloseCore();
});

test('invented words in the ending never play and only the reading is retried',async()=>{
  const f=fixture(response);
  ask(f);
  await tick();
  f.reader(b,b+' Toch?',true,1);
  f.reader(a,a,true,0);
  await tick();
  assert.equal(f.players.length,1);
  assert.equal(f.scripts.at(-1),b);
  f.reader(b,b,true,0);
  await tick();
  assert.equal(f.players.length,2);
  assert.equal(f.jobs.length,1);
  f.pc.evaCloseCore();
});

test('a stalled tail connection falls back to the main reader',async()=>{
  const f=fixture(response,false,{stall:true});
  ask(f);
  await tick();
  f.reader(a,a,true,0);
  await new Promise(resolve=>setTimeout(resolve,940));
  assert.deepEqual(f.scripts,[a,b]);
  f.reader(b,b,true,0);
  await tick();
  assert.equal(f.players.length,2);
  assert.equal(f.jobs.length,1);
  f.pc.evaCloseCore();
});

test('a new speaker interrupts both readers before either is audible',async()=>{
  const f=fixture(response);
  ask(f);
  await tick();
  f.reader(b,b,true,1);
  f.send({type:'turn.created',turn:{role:'user',id:'u2',transcript:'Stop'}});
  await tick();
  assert.equal(f.players.length,0);
  assert.ok(f.peers.every(p=>p.closed));
  assert.equal(f.jobs.length,1);
  f.pc.evaCloseCore();
});

test('only identical newly authorized text may reuse one completed clip within a call',async()=>{
  const f=fixture(['Het is droog.','Het is droog.','Het is niet droog.'],false,{hash:true});
  ask(f);
  await tick();
  f.reader('Het is droog.','Het is droog.',true);
  await tick();
  const result=f.players[0].buffer;
  ask(f,'u2');
  await tick();
  assert.equal(f.jobs.length,2);
  assert.equal(f.scripts.length,1);
  assert.equal(f.players[1].buffer,result);
  ask(f,'u3');
  await tick();
  assert.equal(f.jobs.length,3);
  assert.equal(f.players.length,2);
  assert.equal(f.scripts.at(-1),'Het is niet droog.');
  f.pc.evaCloseCore();
  const fresh=fixture('Het is droog.',false,{hash:true});
  ask(fresh);
  await tick();
  assert.equal(fresh.players.length,0);
  assert.equal(fresh.scripts.length,1);
  fresh.pc.evaCloseCore();
});

test('a failed Core call cannot replay previous audio',async()=>{
  const f=fixture(['Gelukt.',null],false,{hash:true});
  ask(f);
  await tick();
  f.reader('Gelukt.','Gelukt.',true);
  await tick();
  ask(f,'u2');
  await tick();
  assert.equal(f.jobs.length,2);
  assert.equal(f.players.length,1);
  f.pc.evaCloseCore();
});

test('handoff after assistant creation still submits once even when the provider closes an empty turn',async()=>{
  for (const emptyFirst of [true,false]) {
    const f=fixture('Klopt.',false,{direct:true});
    const turn={id:'u',role:'user',transcript:'Wat is er afgesproken?'};
    const assistant={id:'maybe',role:'assistant',transcript:''};
    f.send({type:'turn.created',turn});
    f.send({type:'turn.done',turn});
    f.send({type:'turn.created',turn:assistant});
    if (emptyFirst) f.send({type:'turn.done',turn:assistant});
    f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
    f.send({type:'turn.done',turn:assistant});
    await tick();
    assert.equal(f.gate.value,0);
    assert.equal(f.jobs.length,1);
    f.reader('Klopt.','Klopt.',true);
    await tick();
    assert.equal(f.players.length,1);
    f.pc.evaCloseCore();
  }
});

test('a repeated interrupted user turn cannot replace the follow-up on the wall',async t=>{
  const f=fixture('Morgen is het droog.',false,{direct:true,native:true,offload:true});
  t.after(()=>f.pc.evaCloseCore());
  const first={id:'u',role:'user',transcript:'Vertel verder.'};
  const old={id:'a',role:'assistant',transcript:'Het verhaal ging verder.'};
  const next={id:'v',role:'user',transcript:'En morgen?'};
  const delegate=turn=>f.send({type:'delegation.created',item:{
    type:'delegation',target:'client',handoff_id:'h'+turn.id,user_bidi_turn_id:turn.id}});
  f.send({type:'turn.created',turn:first});
  f.send({type:'turn.done',turn:first});
  f.send({type:'turn.created',turn:old});
  assert.equal(f.track.enabled,true);
  f.send({type:'turn.created',turn:next});
  assert.equal(f.track.enabled,false);
  // A redelivery of the interrupted turn must not claim the new speaker's slot.
  f.send({type:'turn.created',turn:first});
  f.send({type:'turn.done',turn:first});
  delegate(first);
  f.send({type:'turn.done',turn:old});
  f.send({type:'turn.done',turn:next});
  delegate(next);
  await tick();
  assert.deepEqual(f.jobs.map(j=>j.transcript),[next.transcript]);
  assert.deepEqual(f.ui.filter(e=>e.type==='turn.created' && e.turn.role==='user').map(e=>e.turn.id),['u','v']);
  assert.equal(f.players.length,1);
  assert.equal(f.pc.evaDelivery.played_replies,1);
});

test('an interruption closes the remote stream until a new assistant turn',async()=>{
  const f=fixture('unused',false,{direct:true});
  const first={id:'u',role:'user',transcript:'Geef een voorbeeld.'};
  const old={id:'a',role:'assistant',transcript:'Hier is het.'};
  const next={id:'v',role:'user',transcript:'Stop!'};
  f.send({type:'turn.created',turn:first});
  f.send({type:'turn.done',turn:first});
  f.send({type:'turn.created',turn:old});
  f.send({type:'turn.created',turn:next});
  f.send({type:'turn.done',turn:old});
  f.send({type:'turn.done',turn:next});
  f.send({type:'turn.created',turn:old});
  assert.equal(f.gate.value,0);
  assert.equal(f.jobs.length,0);
  f.pc.evaCloseCore();
});

test('explicit display uses the actual text before the matching caption and voice, even without provider delegation',async()=>{
  for (const mode of ['show','close','deny','guest','hidden']) {
    const sheets=[];
    const document={hidden:mode==='hidden',body:{appendChild:s=>sheets.push(s)},
      addEventListener(){},removeEventListener(){},createElement:()=>({
        style:{},clientHeight:100,getClientRects:()=>[1],setAttribute(){},appendChild(el){this.button=el;},
        append(h,b){this.header=h;this.content=b;},remove(){sheets.pop();}
      })};
    const card='One\n<img src=x>', text='Dit is je overzicht.';
    const f=fixture(text,false,{direct:true,native:true,offload:true,document,card,shield:mode==='guest'});
    const transcript=mode==='deny'?'Laat dat niet op het scherm zien.':mode==='close'
      ?'Eva, haal dat eens naar voren.':'Wil je dat op het wands cherm laten zien?';
    const turn={id:'u',role:'user',transcript};
    f.send({type:'turn.created',turn});
    f.send({type:'turn.done',turn});
    await tick();
    if(mode==='show'||mode==='close'){
      assert.equal(f.jobs[0].show_on_wall,true);
      assert.match(sheets[0].style.cssText,/position:fixed;top:0;left:0;right:0;bottom:0/);
      assert.match(sheets[0].header.button.textContent,/Sluiten/);
      assert.equal(sheets[0].header.textContent,text);
      assert.equal(sheets[0].content.textContent,card);
      assert.deepEqual(f.scripts,[text]);
      if(mode==='close') sheets[0].header.button.onclick();
      else f.send({type:'turn.created',turn:{...turn,id:'next'}});
      assert.equal(sheets.length,0);
    } else {
      assert.equal(sheets.length,0);
      assert.equal(f.scripts.length,0);
    }
    f.pc.evaCloseCore();
  }
});

test('ten consecutive display handoffs stay on one peer, including a late probe, delayed answer, empty reply and repeated events',async()=>{
  const answers=Array.from({length:10},(_,i)=>i===4?'':'Bevestigd '+i+'.');
  let release;
  const responses=answers.slice();
  responses[7]=new Promise(r=>{release=r;});
  const f=fixture(responses,false,{direct:true,native:true,offload:true});
  for (let i=0;i<10;i++) {
    const id='input_'+i;
    const turn={id,role:'user',transcript:'Controleer stap '+i+'.'};
    const handoff={type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h'+i,user_bidi_turn_id:id}};
    let resume;
    f.pc.evaProbe={id,check:i===2?new Promise(r=>{resume=r;}):Promise.resolve()};
    f.send({type:'turn.created',turn});
    f.send(handoff);
    f.send(handoff);
    f.send({type:'turn.done',turn});
    if (resume) {
      await tick();
      assert.equal(f.jobs.length,i);
      resume();
    }
    await tick();
    f.send({type:'turn.done',turn});
    f.send(handoff);
    await tick();
    assert.equal(f.jobs.length,i+1);
    assert.equal(f.jobs[i].turn_id,id);
    assert.equal(f.jobs[i].transcript,turn.transcript);
    if (i===7) {
      assert.deepEqual(f.scripts,answers.slice(0,i).filter(Boolean));
      release(answers[i]);
      await tick();
    }
    assert.deepEqual(f.scripts,answers.slice(0,i+1).filter(Boolean));
  }
  assert.equal(f.peers.length,0);
  assert.equal(f.streams.length,1);
  assert.deepEqual(f.scripts,answers.filter(Boolean));
  assert.equal(f.players.length,9);
  assert.equal(f.pc.evaDelivery.played_replies,9);
  assert.equal(f.pc.evaDelivery.submitted,10);
  assert.deepEqual(f.ui.filter(e=>e.type==='turn.done' && e.turn.role==='assistant').map(e=>e.turn.transcript),answers);
  f.pc.evaCloseCore();
});

test('early first word precedes the user turn and mirrored fragments are counted only once',async()=>{
  const f=fixture('Klopt.',false,{direct:true,native:true,offload:true,early:true,preview:()=>null});
  const turn={id:'u',role:'user'};
  f.send({type:'input_transcript.added',item:{text:'Hoe'}});
  assert.equal(f.fragments.length,0);
  f.send({type:'turn.created',turn});
  await tick();
  for (const word of [' laat',' is',' het?']) {
    f.send({type:'input_transcript.added',item:{text:word}});
    f.send({type:'turn.delta',turn_id:'u',delta:word});
    await tick();
  }
  await new Promise(resolve=>setTimeout(resolve,430));
  assert.deepEqual(f.fragments,['Hoe laat is het?']);
  assert.equal(f.jobs.length,0);
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
  f.send({type:'turn.done',turn:{...turn,transcript:'Hoe laat is het nu?'}});
  await tick();
  assert.equal(f.jobs.length,1);
  assert.equal(f.jobs[0].transcript,'Hoe laat is het nu?');
  f.pc.evaCloseCore();
});

test('native speech warms only the muted reader before a provider turn',async t=>{
  const f=fixture('Klaar.',false,{direct:true,native:true,offload:true,early:true,pcm:true});
  t.after(()=>f.pc.evaCloseCore());
  f.pc.evaPreviewReady();
  f.pc.evaPreviewReady();
  await tick();
  assert.equal(f.warmups.length,1);
  const {turn_id,...body}=f.warmups[0];
  assert.match(turn_id,/^local_\d+$/);
  assert.deepEqual(body,{session_id:'mic',turn_token:'opaque',stream_audio:true,warm_reader:true});
  assert.equal(f.track.enabled,false);
  assert.equal(f.jobs.length+f.scripts.length+f.players.length+f.peers.length,0);
  assert.equal(f.ui.some(event=>event.type==='turn.created'),false);
  f.send({type:'turn.created',turn:{id:'u',role:'user',transcript:'Hoe warm'}});
  f.pc.evaPreviewReady();
  await tick();
  assert.equal(f.warmups.length,1);
  assert.equal(f.jobs.length,0);
  f.send({type:'turn.created',turn:{id:'next',role:'user',transcript:'Hoe koud'}});
  f.pc.evaPreviewReady();
  await tick();
  assert.equal(f.warmups.length,2);
  assert.notEqual(f.warmups[1].turn_id,turn_id);
  f.pc.evaCloseCore();
  f.pc.evaPreviewReady();
  await tick();
  assert.equal(f.warmups.length,2);
});

test('a handoff starts preparation while a partial transcript is still pending',async t=>{
  let startBatch, release;
  const waiting=new Promise(resolve=>{release=resolve;});
  const hints=[];
  const f=fixture('Klaar.',false,{direct:true,native:true,offload:true,early:true,
    schedule:(fn,ms)=>{if(ms===400)startBatch=fn; return setTimeout(fn,60000);},
    preview:(words,handoff)=>{hints.push(handoff);return handoff?null:waiting;}});
  t.after(()=>{release(null);f.pc.evaCloseCore();});
  f.send({type:'turn.created',turn:{id:'u',role:'user',transcript:'Hoe warm is het'}});
  startBatch();
  await tick();
  assert.deepEqual(hints,[false]);
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
  await tick();
  assert.deepEqual(hints,[false,true]);
  release(null);
  await tick();
  assert.equal(f.jobs.length,0);
  assert.equal(f.track.enabled,false);
});

test('a handoff flushes the wall preview once and the final words alone reach Core',async t=>{
  const hints=[];
  const f=fixture('Klaar.',false,{direct:true,native:true,offload:true,early:true,
    preview:(words,handoff)=>{hints.push([words,handoff]);return null;}});
  t.after(()=>f.pc.evaCloseCore());
  const turn={id:'u',role:'user',transcript:'Bekijk mijn'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.delta',turn_id:'u',delta:' planning'});
  const request={type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}};
  f.send(request); f.send(request);
  await tick();
  assert.deepEqual(hints,[['Bekijk mijn planning',true]]);
  assert.equal(f.jobs.length,0);
  f.send({type:'turn.done',turn:{...turn,transcript:'Bekijk mijn planning voor morgen.'}});
  await new Promise(resolve=>setTimeout(resolve,430));
  assert.equal(hints.length,1);
  assert.deepEqual(f.jobs.map(x=>x.transcript),['Bekijk mijn planning voor morgen.']);
});

test('the negotiated room hint mutes guesses and routes each final once without waiting for delegation',async t=>{
  const questions=['Hoe warm is het in de woonkamer?', 'Wat is daar nu de temperatuur?',
    'En de luchtvochtigheid?', 'En in de keuken?', 'Nee, ik bedoel de woonkamer.'];
  const answers=['20 graden.', '21 graden.', '52 procent.', '46 procent.', '53 procent.'];
  const hints=[];
  const f=fixture(answers,false,{direct:true,native:true,offload:true,early:true,pcm:true,roomReading:true,
    roomPattern:questions.map(q=>q.slice(0,-1)).join('|'),
    preview:(words,handoff)=>{hints.push([words,handoff]);return null;}});
  t.after(()=>f.pc.evaCloseCore());
  for (const [i,transcript] of questions.entries()) {
    const id='room'+i;
    const first=transcript.indexOf(' ');
    f.send({type:'turn.created',turn:{id,role:'user',transcript:transcript.slice(0,first)}});
    f.send({type:'turn.delta',turn_id:id,delta:transcript.slice(first)});
    f.send({type:'turn.created',turn:{id:'guess'+i,role:'assistant'}});
    await tick();
    assert.equal(f.track.enabled,false);
    assert.equal(f.jobs.length,i);
    const done={type:'turn.done',turn:{id,role:'user',transcript}};
    f.send(done); f.send(done);
    await tick();
    assert.equal(f.jobs.length,i+1);
    assert.equal(f.jobs[i].transcript,transcript);
    assert.equal(f.jobs[i].turn_id,id);
    assert.equal(f.jobs[i].played_turn_id,i?'room'+(i-1):undefined);
    f.send({type:'turn.done',turn:{id:'guess'+i,role:'assistant',transcript:'Verouderd.'}});
  }
  assert.deepEqual(hints,questions.map(q=>[q,true]));
  assert.deepEqual(f.scripts,answers);
  assert.equal(f.pc.evaDelivery.played_replies,questions.length);
  assert.equal(f.pc.evaDelivery.handoffs,0);
  assert.equal(f.track.enabled,false);
});

for (const mode of ['interrupted','another topic']) test('no room playback confirmation after '+mode,async t=>{
  const f=fixture('Vers gemeten.',false,{direct:true,native:true,offload:true,early:true,pcm:true,
    roomReading:true,played:mode!=='interrupted',roomPattern:'en in de keuken',preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  function say(id,transcript) {
    const turn={id,role:'user',transcript};
    f.send({type:'turn.created',turn});
    f.send({type:'turn.done',turn});
  }
  say('one','En in de keuken?');
  await tick();
  if (mode==='another topic') {
    say('other','Hallo Eva.');
    const turn={role:'assistant',id:'direct',transcript:'Hoi.'};
    f.send({type:'turn.created',turn});
    f.send({type:'turn.done',turn});
  }
  say('two','En in de keuken?');
  await tick();
  assert.deepEqual(f.jobs.map(j=>j.turn_id),['one','two']);
  assert.equal(f.jobs[1].played_turn_id,undefined);
});

test('a final room question wins even without a matching fragment, other speech remains direct',async t=>{
  const f=fixture('Vers gemeten.',false,{direct:true,native:true,offload:true,early:true,
    roomPattern:'en in de keuken',preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  const turn={id:'final',role:'user',transcript:'En'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.done',turn:{...turn,transcript:'En in de keuken?'}});
  await tick();
  assert.deepEqual(f.jobs.map(x=>x.transcript),['En in de keuken?']);
  const next={id:'other',role:'user',transcript:'Hoe gaat het?'};
  f.send({type:'turn.created',turn:next});
  f.send({type:'turn.done',turn:next});
  f.send({type:'turn.created',turn:{role:'assistant',id:'direct'}});
  assert.equal(f.track.enabled,true);
  assert.equal(f.jobs.length,1);
});

test('a muted Core read overlaps the single voice probe with a late final, never executes fragments',async t=>{
  const f=fixture('Gemeten.',false,{direct:true,native:true,offload:true,early:true,
    roomPattern:'en in de keuken',preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  const turn={id:'u',role:'user',transcript:'En in de keuken?'};
  const probes=[];
  let release;
  f.pc.evaHoldSpeaker=id=>{
    probes.push(id);
    f.pc.evaProbe={id,check:new Promise(resolve=>{release=resolve;}),reason:'submitted'};
  };
  const answer={type:'turn.created',turn:{role:'assistant',id:'muted'}};
  f.send({type:'turn.created',turn});
  f.send(answer); f.send(answer);
  await tick();
  assert.deepEqual(probes,['u']);
  assert.equal(f.track.enabled,false);
  assert.deepEqual(f.jobs,[]);
  release();
  await tick();
  assert.deepEqual(f.jobs,[]);
  const transcript='Nee, in de woonkamer.';
  f.send({type:'turn.done',turn:{...turn,transcript}});
  await tick();
  assert.deepEqual(f.jobs.map(j=>j.transcript),[transcript]);
  assert.equal(f.jobs[0].speaker_check,'submitted');
  assert.deepEqual(f.scripts,['Gemeten.']);
});

test('direct speech announced before final user text does not submit a second request',async()=>{
  const f=fixture('Onnodig',false,{direct:true,native:true,offload:true});
  const turn={id:'u',role:'user',transcript:'Hoi Eva'};
  const answer={id:'a',role:'assistant'};
  f.send({type:'turn.created',turn});
  f.send({type:'output_transcript.added',item:{text:'Hoi!'}});
  f.send({type:'turn.created',turn:answer});
  f.send({type:'turn.done',turn});
  f.send({type:'output_transcript.added',item:{turn_id:'old',text:'Ik zoek het op.'}});
  f.send({type:'output_transcript.added',item:{text:'Losse oude zin.'}});
  assert.equal(f.ui.filter(e=>e.type==='output_transcript.added').length,0);
  f.send({type:'turn.done',turn:{...answer,transcript:'Hoi!'}});
  assert.deepEqual(f.ui.filter(e=>e.type==='output_transcript.added').map(e=>[e.turn_id,e.delta]),[['a','Hoi!']]);
  await tick();
  assert.equal(f.ui.filter(e=>e.type==='output_transcript.added').length,1);
  assert.equal(f.ui.filter(e=>e.type==='turn.done'&&e.turn.role==='assistant').length,1);
  assert.equal(f.jobs.length,0);
  f.pc.evaCloseCore();
});

test('a second empty start cannot swallow a delayed complete question',async t=>{
  const f=fixture('Antwoord.',false,{direct:true,native:true,offload:true});
  t.after(()=>f.pc.evaCloseCore());
  const turn={id:'first',role:'user'};
  const noise={id:'noise',role:'user'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.created',turn:noise});
  f.send({type:'turn.done',turn:{...noise,transcript:'[noise]'}});
  f.send({type:'turn.done',turn:{...turn,transcript:'Lees mijn bericht.'}});
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:turn.id}});
  await tick();
  assert.deepEqual(f.jobs.map(j=>j.transcript),['Lees mijn bericht.']);
  assert.equal(f.ui.find(e=>e.type==='turn.created' && e.turn.id===turn.id).withoutSample,true);
  assert.equal(f.players.length,1);
});

test('a newer confirmed question retires old noise candidates and delayed text',async t=>{
  const f=fixture('Nieuw.',false,{direct:true,native:true,offload:true});
  t.after(()=>f.pc.evaCloseCore());
  const old={id:'first',role:'user'};
  const next={id:'next',role:'user',transcript:'Mijn nieuwe vraag.'};
  f.send({type:'turn.created',turn:old});
  f.send({type:'turn.created',turn:next});
  f.send({type:'turn.done',turn:{...old,transcript:'Oude opdracht.'}});
  f.send({type:'turn.done',turn:next});
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:next.id}});
  await tick();
  assert.deepEqual(f.jobs.map(j=>j.transcript),[next.transcript]);
});

test('empty answer announcement times out once; late IDs cannot start a second answer',async t=>{
  const timers=new Map();
  const schedule=(fn,ms)=>{const key=setTimeout(()=>{},60000);timers.set(ms,{fn,key});return key;};
  const f=fixture('Antwoord.',false,{direct:true,native:true,offload:true,schedule});
  t.after(()=>{f.pc.evaCloseCore();for(const x of timers.values())clearTimeout(x.key);});
  const turn={id:'u',role:'user',transcript:'Een vraag.'};
  const answer={id:'late',role:'assistant'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.done',turn});
  f.send({type:'turn.created',turn:answer});
  const timeout=timers.get(4500);
  assert.ok(timeout && !timeout.key._destroyed);
  timeout.fn();
  await tick();
  f.send({type:'turn.done',turn:{...answer,transcript:'Oud.'}});
  assert.equal(f.jobs.length,1);
  assert.equal(f.players.length,1);
  assert.equal(f.track.enabled,false);
});

test('unlabelled fragments keep a long live reply from starting a second answer',async t=>{
  const timers=new Map();
  const schedule=(fn,ms)=>{const key=setTimeout(()=>{},60000);timers.set(ms,{fn,key});return key;};
  const f=fixture('Geen tweede antwoord.',false,{direct:true,native:true,offload:true,schedule});
  t.after(()=>{f.pc.evaCloseCore();for(const x of timers.values())clearTimeout(x.key);});
  const turn={id:'u',role:'user',transcript:'Vertel verder.'};
  const answer={id:'a',role:'assistant'};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.done',turn});
  f.send({type:'turn.created',turn:answer});
  f.send({type:'output_transcript.added',item:{text:'De eerste zin.'}});
  assert.equal(timers.get(4500).key._destroyed,true);
  timers.get(12000).fn();
  await tick();
  assert.equal(f.jobs.length,0);
  assert.equal(f.track.enabled,false);
  assert.equal(f.ui.filter(e=>e.type==='turn.done'&&e.turn.role==='assistant').length,1);
});

test('both valid final transcripts survive overlapping empty starts',async t=>{
  const f=fixture('Nieuw.',false,{direct:true,native:true,offload:true});
  t.after(()=>f.pc.evaCloseCore());
  for (const id of ['one','two']) f.send({type:'turn.created',turn:{role:'user',id}});
  for (const id of ['one','two']) f.send({type:'turn.done',turn:{role:'user',id,transcript:'Vraag '+id}});
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'two'}});
  await tick();
  assert.deepEqual(f.ui.filter(e=>e.type==='turn.done'&&e.turn.role==='user').map(e=>e.turn.id),['one','two']);
  assert.deepEqual(f.jobs.map(j=>j.transcript),['Vraag two']);
});

test('timed V3 speech opens the wall track before the late answer ID, never on a stale or delegated word',async t=>{
  const word=(type,id,text,start_ms)=>({type:type+'.added',start_ms,end_ms:start_ms+200,item:{type,id,text}});
  const f=fixture('unused',false,{direct:true,native:true,offload:true,early:true,preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  const ask=(id,ms,text='Wat is de hoofdstad van Spanje?')=>{
    f.send(word('input_transcript',id+'-input',text,ms));
    f.send({type:'turn.created',turn:{role:'user',id}});
  };
  const out=(ms)=>word('output_transcript','item'+ms,'Madrid',ms);
  ask('u',2400);
  f.send(out(1800));
  f.send({...out(2600),turn_id:'some-other-answer'});
  f.send({type:'output_transcript.added',item:{text:'Losse tekst'}});
  assert.equal(f.track.enabled,false);
  f.send(out(2800));
  assert.equal(f.track.enabled,true);
  assert.equal(f.ui.filter(e=>e.type==='output_transcript.added').length,0);
  f.send({type:'turn.done',turn:{id:'u',role:'user',transcript:'Wat is de hoofdstad van Spanje?'}});
  f.send({type:'turn.created',turn:{id:'a',role:'assistant'}});
  f.send({type:'turn.done',turn:{id:'a',role:'assistant',transcript:'Madrid.'}});
  assert.equal(f.ui.filter(e=>e.type==='output_transcript.added').length,1);
  ask('b',9000,'Lees mijn berichten');
  f.send(out(2800));
  assert.equal(f.track.enabled,false);
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'b'}});
  f.send(out(9200));
  assert.equal(f.track.enabled,false);
  assert.equal(f.jobs.length,0);
});

test('no early voice after interruption or during a request to show a document',t=>{
  for (const visual of [true,false]) {
    const f=fixture('unused',false,{direct:true,native:true,offload:true,early:true,preview:()=>null});
    t.after(()=>f.pc.evaCloseCore());
    if (!visual) f.send({type:'turn.created',turn:{id:'a',role:'user',transcript:'Hallo'}});
    f.send({type:'turn.created',turn:{id:'b',role:'user'}});
    f.send({type:'input_transcript.added',start_ms:2000,end_ms:2200,
      item:{id:'in',type:'input_transcript',text:visual?'Laat het op het scherm zien':'Wacht'}});
    f.send({type:'output_transcript.added',start_ms:2200,end_ms:2400,
      item:{id:'out',type:'output_transcript',text:'Voorbeeld'}});
    assert.equal(f.track.enabled,false);
  }
});

test('timed words across a 400 ms slot stop the duplicate handoff even if the answer ID is missing',t=>{
  for (const finalFirst of [true,false]) {
    const timers=new Map();
    const schedule=(fn,ms)=>{const key=setTimeout(()=>{},60000);timers.set(ms,{fn,key});return key;};
    const f=fixture('unused',false,{direct:true,native:true,offload:true,early:true,preview:()=>null,schedule});
    t.after(()=>{ f.pc.evaCloseCore(); for (const v of timers.values()) clearTimeout(v.key); });
    const turn={id:'u',role:'user',transcript:'Hoofdstad van Italië?'};
    f.send({type:'turn.created',turn:{id:'u',role:'user'}});
    f.send({type:'input_transcript.added',start_ms:2000,end_ms:2400,item:{id:'i',type:'input_transcript',text:turn.transcript}});
    if (finalFirst) f.send({type:'turn.done',turn});
    f.send({type:'output_transcript.added',start_ms:2000,end_ms:2400,item:{id:'a',type:'output_transcript',text:'Rome'}});
    if (!finalFirst) f.send({type:'turn.done',turn});
    assert.equal(f.track.enabled,true);
    assert.ok(!timers.has(4500) || timers.get(4500).key._destroyed);
    timers.get(12000).fn();
    assert.equal(f.track.enabled,false);
    assert.equal(f.jobs.length,0);
  }
});

for (const early of [false,true]) test('split screen request mutes a competing answer, ID first='+early,async t=>{
  const hints=[];
  const f=fixture('Hier is het.',false,{direct:true,native:true,offload:true,early:true,
    preview:(words,flag)=>{hints.push([words,flag]);return null;}});
  t.after(()=>f.pc.evaCloseCore());
  const turn={role:'user',id:'u',transcript:'Laat de planning'};
  f.send({type:'turn.created',turn});
  const answer={type:'turn.created',turn:{role:'assistant',id:'early'}};
  if (early) f.send(answer);
  f.send({type:'turn.delta',turn_id:'u',delta:' op het scherm zien'});
  await tick();
  f.send({type:'turn.delta',turn_id:'u',delta:' voor komende week'});
  if (!early) f.send(answer);
  await tick();
  assert.equal(f.track.enabled,false);
  assert.deepEqual(hints,[['Laat de planning op het scherm zien',true]]);
  assert.equal(f.jobs.length,0);
  f.send({type:'turn.done',turn:{...turn,transcript:'Laat de planning op het scherm zien voor morgen'}});
  await tick();
  assert.equal(f.jobs.length,1);
  assert.equal(f.jobs[0].show_on_wall,true);
  assert.equal(f.jobs[0].transcript,'Laat de planning op het scherm zien voor morgen');
});

test('a bounded preview suppresses redundant hints but never supersedes a correction',async t=>{
  const timers=[];
  const schedule=(fn,ms)=>{const key=setTimeout(()=>{},60000);timers.push({fn,ms,key});return key;};
  const preview=Object.assign(()=>null,{complete:true});
  const f=fixture('Geregeld.',false,{direct:true,native:true,offload:true,early:true,preview,schedule});
  t.after(()=>{f.pc.evaCloseCore();for(const t of timers) clearTimeout(t.key);});
  f.send({type:'turn.created',turn:{id:'u',role:'user',transcript:'Waar'}});
  for (const delta of [' kan',' ik',' dat',' vinden',' ']) f.send({type:'turn.delta',turn_id:'u',delta});
  const group=timers.filter(x=>x.ms===400);
  assert.equal(group.length,1);
  assert.ok(!group[0].key._destroyed);
  group[0].fn();
  await tick();
  f.send({type:'turn.delta',turn_id:'u',delta:'in mijn agenda?'});
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:'u'}});
  await tick();
  assert.deepEqual(f.fragments,['Waar kan ik dat vinden ']);
  assert.equal(f.jobs.length,0);
  f.send({type:'turn.done',turn:{role:'user',id:'u',transcript:'Waar kan ik dat vinden in mijn mail?'}});
  await tick();
  assert.deepEqual(f.jobs.map(x=>x.transcript),['Waar kan ik dat vinden in mijn mail?']);
});

for (const mode of ['first','repeat','different','correction','miss']) test('local task audio with a late provider transcript, '+mode,async t=>{
  const first=mode==='first'||mode==='miss';
  const matched=first || mode==='repeat';
  const task={matched:mode!=='different',miss:mode==='miss'};
  const answer='De kaart is geplaatst.';
  const f=fixture([answer,matched?answer:'Ik controleer de wijziging.'],false,
    {direct:true,native:true,offload:true,early:true,pcm:true,task,firstTask:first,preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  const initial='Is de kaart klaar?';
  function provider(id,words) {
    const turn={id,role:'user',transcript:words};
    f.send({type:'turn.created',turn});
    f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h'+id,user_bidi_turn_id:id}});
    f.send({type:'turn.done',turn});
  }
  if (!first) provider('first',initial);
  await tick();
  const prior=first?0:1;
  assert.equal(f.pc.evaDelivery.played_replies,prior);
  let release;
  const check=new Promise(resolve=>{release=resolve;});
  const probes=[];
  f.pc.evaTaskSpeaker=id=>{probes.push(id);return {id,check,reason:'submitted'};};
  for (const samples of [8000,16000]) {
    task.sample={pcm:Buffer.alloc(samples*2).toString('base64'),samples,quiet:samples===16000};
    f.pc.evaPreviewReady();
    await tick();
    assert.equal(f.jobs.length,prior);
  }
  assert.equal(f.chunks.length,2);
  const local=f.chunks[0].turn_id;
  assert.match(local,/^local_\d+$/);
  for (const [i,chunk] of f.chunks.entries()) {
    assert.equal(chunk.turn_id,local);
    assert.equal(chunk.session_id,'mic');
    assert.equal(chunk.turn_token,'opaque');
    assert.equal(chunk.task_audio,true);
    assert.equal(chunk.offset,8000*i);
    assert.equal(chunk.final,i===1);
    assert.equal(Buffer.from(chunk.pcm,'base64').length,16000);
    assert.equal(chunk.transcript,undefined);
  }
  assert.deepEqual(probes,task.matched?[local]:[]);
  const corrected=initial+' Controleer ook de verlichting.';
  if (mode==='correction') {
    f.send({type:'turn.created',turn:{id:'second',role:'user',transcript:initial}});
    f.send({type:'turn.created',turn:{id:'candidate',role:'assistant'}});
    assert.equal(f.track.enabled,false);
    f.send({type:'turn.done',turn:{id:'second',role:'user',transcript:corrected}});
    await tick();
  }
  release();
  await tick();
  assert.equal(f.jobs.length,prior+(mode==='different'?0:1));
  if (matched && !task.miss) {
    const repeat=f.jobs[prior];
    assert.equal(repeat.turn_id,local);
    assert.equal(repeat.task_audio,true);
    assert.equal(repeat.stream_audio,true);
    assert.equal(repeat.transcript,undefined);
    assert.equal(f.pc.evaDelivery.played_replies,prior+1);
  }
  if (mode!=='correction') provider('second',matched?'is de kaart klaar':corrected);
  await tick();
  assert.equal(f.jobs.length,prior+(task.miss?2:1));
  if (task.miss) {
    assert.equal(f.jobs[1].turn_id,local);
    assert.equal(f.jobs[1].transcript,'is de kaart klaar');
  }
  assert.deepEqual(f.scripts,[...(first?[]:[answer]),matched?answer:'Ik controleer de wijziging.']);
  assert.equal(f.pc.evaDelivery.played_replies,prior+1);
  assert.equal(f.track.enabled,false);
  if (!matched) {
    assert.equal(f.jobs[prior].turn_id,'second');
    assert.equal(f.jobs[prior].transcript,corrected);
    assert.equal(f.jobs[prior].task_audio,undefined);
  }
});

function roomFixture(t,task,answers,options={}) {
  task.room='hoe warm is het in de woonkamer';
  task.matched=true;
  task.sample={pcm:Buffer.alloc(32000).toString('base64'),samples:16000,quiet:true,captureId:1};
  const f=fixture(answers,false,{direct:true,native:true,offload:true,early:true,pcm:true,
    task,firstTask:true,taskProof:true,roomPattern:'hoe warm is het in de woonkamer|wat is daar nu de temperatuur',
    preview:()=>null,...options});
  t.after(()=>f.pc.evaCloseCore());
  f.pc.evaTaskSpeaker=id=>({id,check:task.check || Promise.resolve(),reason:'submitted'});
  f.pc.evaPreviewReady();
  f.say=(id,transcript)=>{
    const turn={id,role:'user',transcript};
    f.send({type:'turn.created',turn});
    f.send({type:'turn.done',turn});
    f.send({type:'turn.done',turn});
  };
  return f;
}

for (const mode of ['owner','guest','no reference','interrupted']) test('local room read before provider final, '+mode,async t=>{
  const result=mode==='guest'?{guest_reply:true}:mode==='no reference'?{}:{room_reading:true};
  const answer=mode==='guest'?'Ik kan die gegevens niet delen.':'Het is 21 graden.';
  const f=roomFixture(t,{result},answer,{played:mode!=='interrupted'});
  await tick();
  assert.equal(f.chunks[0].local_rooms,true);
  const local=f.chunks[0].turn_id;
  assert.equal(f.jobs.length,1);
  assert.equal(f.jobs[0].turn_id,local);
  assert.equal(f.jobs[0].task_audio,true);
  assert.equal(f.jobs[0].transcript,undefined);
  assert.equal(f.jobs[0].speaker_check,'submitted');
  assert.deepEqual(f.scripts,[answer]);
  assert.equal(f.pc.evaDelivery.played_replies,mode==='interrupted'?0:1);
  f.say('provider','Hoe warm is het in de woonkamer?');
  await tick();
  assert.equal(f.jobs.length,1);
  assert.deepEqual(f.scripts,[answer]);
  assert.equal(f.track.enabled,false);
  f.say('next','Wat is daar nu de temperatuur?');
  await tick();
  assert.equal(f.jobs.length,2);
  assert.equal(f.jobs[1].played_turn_id,mode==='owner'?local:undefined);
});

for (const mode of ['miss','different room','different quantity','public','wrong kind']) test('local measurement fallback, '+mode,async t=>{
  let release;
  const correction=mode.startsWith('different');
  const result=mode==='public'?{public_fact:true}:mode==='wrong kind'?{task_audio:true}:{room_reading:true};
  const task={result,miss:mode==='miss',check:new Promise(resolve=>{release=resolve;})};
  const answer='Ik controleer de vraag opnieuw.';
  const f=roomFixture(t,task,correction?[answer]:['Oud antwoord.',answer]);
  await tick();
  assert.equal(f.jobs.length,0);
  const transcript=mode==='different room'?'Hoe warm is het in de keuken?':
    mode==='different quantity'?'Wat is de luchtvochtigheid in de woonkamer?':'Hoe warm is het in de woonkamer?';
  if (correction) f.say('provider',transcript);
  release();
  await tick();
  if (!correction) f.say('provider',transcript);
  await tick();
  assert.equal(f.jobs.length,correction?1:2);
  const final=f.jobs.at(-1);
  assert.equal(final.transcript,transcript);
  assert.equal(final.task_audio,undefined);
  assert.equal(final.turn_id,task.miss?f.chunks[0].turn_id:'provider');
  assert.equal(final.speaker_check,task.miss?'submitted':'displaced');
  assert.equal(final.played_turn_id,undefined);
  assert.deepEqual(f.scripts,[answer]);
});

for (const fragment of [true,false]) test('a late local room answer cannot speak over a correction, fragment='+fragment,async t=>{
  let release;
  const pending=new Promise(resolve=>{release=resolve;});
  const f=roomFixture(t,{result:{room_reading:true}},[pending,'Ik controleer de keuken.','Welke ruimte bedoel je?']);
  await tick();
  assert.equal(f.jobs.length,1);
  const turn={id:'provider',role:'user',transcript:'Hoe warm is het in de keuken?'};
  if (fragment) {
    f.send({type:'turn.created',turn:{id:turn.id,role:'user'}});
    f.send({type:'input_transcript.added',item:{id:'i',type:'input_transcript',text:turn.transcript}});
    release('In de woonkamer is het 21 graden.');
    await tick();
    assert.deepEqual(f.scripts,[]);
    f.send({type:'turn.done',turn});
  } else f.say(turn.id,turn.transcript);
  await tick();
  assert.equal(f.jobs.length,2);
  assert.equal(f.jobs[1].speaker_check,'displaced');
  release('In de woonkamer is het 21 graden.');
  await tick();
  assert.deepEqual(f.scripts,['Ik controleer de keuken.']);
  assert.equal(f.pc.evaDelivery.played_replies,1);
  f.say('next','Wat is daar nu de temperatuur?');
  await tick();
  assert.equal(f.jobs[2].played_turn_id,undefined);
});

for (const mode of ['local','final','interrupted','legacy','other']) test('task playback proof on the next verified status, '+mode,async t=>{
  const task={matched:true,sample:{pcm:Buffer.alloc(32000).toString('base64'),samples:16000,quiet:true,captureId:1}};
  const f=fixture('De kaart is geplaatst.',false,{direct:true,native:true,offload:true,early:true,pcm:true,
    task,firstTask:true,statusPattern:'is de (kaart) klaar|hoe ver ben je',taskProof:mode==='legacy'?undefined:true,
    played:mode!=='interrupted',preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  if (mode!=='final') {
    f.pc.evaTaskSpeaker=id=>({id,check:Promise.resolve(),reason:'submitted'});
    f.pc.evaPreviewReady();
    await tick();
  }
  async function say(id,transcript) {
    const turn={id,role:'user',transcript};
    f.send({type:'turn.created',turn});
    f.send({type:'turn.done',turn});
    await tick();
  }
  await say('provider','Is de kaart klaar?');
  assert.equal(f.jobs.length,1);
  assert.equal(f.jobs[0].played_turn_id,undefined);
  if (mode==='other') await say('other','Hallo.');
  await say('next','Hoe ver ben je?');
  assert.equal(f.jobs.length,2);
  assert.equal(f.jobs[1].played_turn_id,['local','final'].includes(mode)?f.jobs[0].turn_id:undefined);
  await say('last','Hoe ver ben je?');
  assert.equal(f.jobs[2].played_turn_id,undefined);
});

// Like the session pattern, exactly one capture holds the named subject.
const statusPattern=String.raw`is de (\p{L}{4,80}) klaar|hoe staat het met de (\p{L}{4,80})`;
for (const mode of ['same','different','missing','empty','miss','missing other','empty correction','missing rephrased']) test('one named lookup per spoken turn with a late final, '+mode,async t=>{
  const task={matched:true,miss:mode==='miss',sample:{pcm:Buffer.alloc(32000).toString('base64'),samples:16000,quiet:true,captureId:1}};
  const timers=new Map();
  const schedule=(fn,ms)=>{timers.set(ms,fn); return 1;};
  const response=mode==='different'?['De kaart is geplaatst.','Ik kan je niet herkennen.','Nieuwe controle.']:'De kaart is geplaatst.';
  const f=fixture(response,false,{direct:true,native:true,offload:true,early:true,pcm:true,
    task,firstTask:true,statusPattern,schedule,preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  f.pc.evaTaskSpeaker=id=>({id,check:Promise.resolve(),reason:'submitted'});
  f.pc.evaPreviewReady();
  await tick();
  const local=f.chunks[0].turn_id;
  assert.equal(f.jobs.length,1);
  assert.equal(f.pc.evaDelivery.played_replies,task.miss?0:1);
  const partial={
    'missing other':['Is de ','fiets klaar?'],
    'empty correction':['Is de kaart klaar?',' Nee, stop de opdracht.'],
    'missing rephrased':['Hoe staat het met de ','kaart?']
  }[mode];
  const turn={id:'provider',role:'user',transcript:partial?.[0] || 'Is de kaart klaar?'};
  f.send({type:'turn.created',turn});
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:turn.id}});
  if (partial) f.send({type:'turn.delta',turn_id:turn.id,delta:partial[1]});
  const final={...turn,transcript:mode==='different'?'Hoe staat het met de fiets?':'Hoe staat het met de KAART?'};
  if (mode.startsWith('empty')) {
    f.send({type:'turn.done',turn:{...turn,transcript:''}});
    timers.get(650)();
  } else if (mode.startsWith('missing')) timers.get(8000)();
  f.send({type:'turn.done',turn:final});
  await tick();
  f.send({type:'turn.done',turn:final});
  await tick();
  if (mode==='different'||task.miss) {
    assert.equal(f.jobs.length,2);
    assert.equal(f.jobs[1].turn_id,task.miss?local:turn.id);
    assert.equal(f.jobs[1].speaker_check,task.miss?'submitted':'displaced');
    assert.equal(f.jobs[1].transcript,final.transcript);
  } else assert.equal(f.jobs.length,1);
  if (mode==='missing other'||mode==='empty correction') {
    assert.deepEqual(f.scripts,[response,'Wil je je vraag met de naam van de opdracht herhalen?']);
  } else assert.deepEqual(f.scripts,mode==='different'?response.slice(0,2):[response]);
  const next={...final,id:'new'};
  f.send({type:'turn.created',turn:next});
  f.send({type:'turn.done',turn:next});
  await tick();
  assert.equal(f.jobs.at(-1).turn_id,next.id);
  assert.equal(f.jobs.at(-1).speaker_check,undefined);
});

for (const resumed of [false,true]) test('local audio bundles a backlog and rejects speech resumed during decoding '+resumed,async t=>{
  let release;
  const task={matched:true,slow:new Promise(resolve=>{ release=resolve; })};
  const f=fixture('De kaart is geplaatst.',false,
    {direct:true,native:true,offload:true,early:true,pcm:true,task,firstTask:true,preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  const probes=[];
  f.pc.evaTaskSpeaker=id=>{probes.push(id);return {id,check:Promise.resolve(),reason:'submitted'};};
  const audio=Buffer.alloc(38400);
  for(let i=0;i<24000;i++) audio[i]=i%251;
  function snapshot(samples,quiet,voiceEnd) {
    task.sample={pcm:audio.subarray(0,samples*2).toString('base64'),samples,quiet,voiceEnd,captureId:2,
      from:offset=>audio.subarray(offset*2,samples*2).toString('base64')};
    f.pc.evaPreviewReady();
  }
  snapshot(5440,false,5440);
  await tick();
  for (const n of [8320,11200,12800]) snapshot(n,false,n);
  snapshot(16000,true,13120);
  await tick();
  assert.equal(f.chunks.length,1);
  assert.deepEqual(f.warmups,[]);
  snapshot(19200,true,resumed?16320:13120);
  release();
  await tick();
  assert.deepEqual(f.chunks.map(c=>[c.offset,c.final]),[[0,false],[5440,true]]);
  assert.deepEqual(Buffer.concat(f.chunks.map(c=>Buffer.from(c.pcm,'base64'))),audio.subarray(0,32000));
  assert.equal(probes.length,resumed?0:1);
  assert.equal(f.jobs.length,resumed?0:1);
});

test('a failed local packet allows one fallback warmup without retrying its audio',async t=>{
  let reject;
  const task={slow:new Promise((_,fail)=>{reject=fail;})};
  const f=fixture('unused',false,
    {direct:true,native:true,offload:true,early:true,pcm:true,task,firstTask:true,preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  task.sample={pcm:Buffer.alloc(16000).toString('base64'),samples:8000,quiet:false,captureId:1};
  f.pc.evaPreviewReady();
  await tick();
  assert.equal(f.chunks.length,1);
  assert.deepEqual(f.warmups,[]);
  reject(new Error('offline'));
  await tick();
  f.pc.evaPreviewReady();
  f.pc.evaPreviewReady();
  await tick();
  assert.equal(f.warmups.length,1);
  assert.equal(f.warmups[0].warm_reader,true);
  assert.equal(f.warmups[0].pcm,undefined);
  assert.equal(f.chunks.length,1);
  assert.deepEqual(f.jobs,[]);
});

for (const mode of ['matched', 'miss', 'provider first', 'same subject', 'other subject', 'extended']) test('delegation during final local recognition preserves one speaker check, '+mode, async t=>{
  const matched=mode==='matched'||mode==='same subject';
  let finish;
  const task={matched:mode!=='miss',wait:new Promise(resolve=>{finish=resolve;})};
  const f=fixture('De kaart is geplaatst.',false,
    {direct:true,native:true,offload:true,early:true,pcm:true,task,firstTask:true,statusPattern,preview:()=>null});
  t.after(()=>f.pc.evaCloseCore());
  const probes=[];
  f.pc.evaHoldSpeaker=(id,recognition)=>{
    if (recognition) recognition.then(()=>{if (!probes.length) probes.push(id);});
    else probes.push(id);
  };
  f.pc.evaTaskSpeaker=id=>{
    if (probes.length) return null;
    probes.push(id);
    return {id,check:Promise.resolve(),reason:'submitted'};
  };
  task.sample={pcm:Buffer.alloc(32000).toString('base64'),samples:16000,quiet:true,captureId:1};
  f.pc.evaPreviewReady();
  await tick();
  const text=mode==='other subject'?'Is de fiets klaar?':mode==='same subject'?'Hoe staat het met de kaart?':'Is de kaart klaar?';
  const turn={id:'provider',role:'user',transcript:text};
  f.send({type:'turn.created',turn});
  if (mode==='extended') {
    const delta=' Controleer ook de lamp.';
    f.send({type:'turn.delta',turn_id:turn.id,delta});
    turn.transcript+=delta;
  }
  f.send({type:'delegation.created',item:{type:'delegation',target:'client',handoff_id:'h',user_bidi_turn_id:turn.id}});
  await tick();
  assert.deepEqual(probes,[]);
  if (mode==='provider first') f.send({type:'turn.done',turn});
  finish();
  await tick();
  assert.deepEqual(probes,[matched ? f.chunks[0].turn_id : turn.id]);
  assert.equal(f.jobs.length,matched || mode==='provider first'?1:0);
  if (mode!=='provider first') f.send({type:'turn.done',turn});
  await tick();
  assert.equal(f.jobs.length,1);
  if (!matched) assert.equal(f.jobs[0].transcript,turn.transcript);
  assert.equal(f.pc.evaDelivery.played_replies,1);
});

for (const transcript of ['Is de plattegrond gelukt?', 'Hoe staat het ermee?'])
for (const corrected of [false, true]) test('a provider answer cannot replace a checked task result: '+transcript+' corrected='+corrected, async t=>{
  const task={matched:false};
  const f=fixture('De kaart is geplaatst.',false,{
    direct:true,native:true,offload:true,early:true,pcm:true,task,firstTask:true,
    statusPattern:String.raw`is (?:de )?\p{L}{4,80} (?:gelukt|klaar)|hoe staat het ermee`,
    preview:()=>null
  });
  t.after(()=>f.pc.evaCloseCore());
  const turn={id:'provider',role:'user',transcript};
  f.send({type:'turn.created',turn});
  f.send({type:'turn.created',turn:{id:'speculative',role:'assistant'}});
  assert.equal(f.track.enabled,false);
  const final=corrected ? {...turn,transcript:turn.transcript+' Controleer ook de verlichting.'} : turn;
  f.send({type:'turn.done',turn:final});
  await tick();
  assert.equal(f.jobs.length,1);
  assert.equal(f.jobs[0].transcript,final.transcript);
  assert.equal(f.jobs[0].task_audio,undefined);
  assert.equal(f.pc.evaDelivery.played_replies,1);
  f.send({type:'turn.done',turn:{id:'speculative',role:'assistant',transcript:'Ik denk het.'}});
  assert.equal(f.track.enabled,false);
  assert.equal(f.jobs.length,1);
});
