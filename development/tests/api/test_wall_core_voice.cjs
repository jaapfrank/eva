const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const src = fs.readFileSync(path.resolve(__dirname,
  '../../../src/eva/adapters/api/dashboard_static/eva-voice.js'), 'utf8');

function fixture() {
  const ui=[], jobs=[], players=[], streams=[], peers=[];
  let capture;
  const stream=()=>({getAudioTracks:()=>[{kind:'audio'}]});
  const node=()=>({connect(){},disconnect(){},stop(){},start(){}});
  class AudioContext {
    sampleRate=48000;
    createMediaStreamDestination(){ return {stream:stream()}; }
    createConstantSource(){ return {...node(),offset:{}}; }
    createMediaStreamSource(){ return node(); }
    createScriptProcessor(){ return capture=node(); }
    createBuffer(){return {copyToChannel(){}};}
    createBufferSource(){return {...node(),start(){players.push(this); this.onended();}};}
    async close(){}
    async resume(){}
  }
  class Peer {
    constructor(){peers.push(this);}
    addTrack(){}
    createDataChannel(){return this.dc={readyState:'open',send(){}};}
    async setRemoteDescription(){
      this.ontrack({track:{kind:'audio'}});
      this.emit({type:'session.started'});
    }
    emit(m){this.dc.onmessage({data:JSON.stringify(m)});}
    close(){}
  }
  const window={};
  vm.runInNewContext(src,{window, AudioContext, AbortController, setTimeout, clearTimeout,
    RTCPeerConnection:Peer, MediaStream:class {},
    Audio:class {async play(){assert.equal(this.muted,true);} pause(){}},
    fetch:async (_,opts)=>{
      jobs.push(JSON.parse(opts.body));
      return {ok:true,json:async()=>({turn_id:'u1',text:'Gelukt.'})};
    }});
  window.evaNegotiateWebrtcOffer=async()=>({ok:true,data:{session_id:'reader',media:'render'}});
  window.evaStopRealtimeSession=()=>{};
  const pc={ontrack:e=>streams.push(e.streams[0]),addEventListener(){}};
  const dc={readyState:'open',addEventListener(){},onmessage:m=>ui.push(JSON.parse(m.data))};
  window.evaBindCoreVoice(pc,dc,{media:'input',session_id:'mic',turn_token:'opaque'});
  const send=m=>dc.onmessage({data:JSON.stringify(m)});
  const raw={};
  pc.ontrack({streams:[raw]});
  send({type:'session.started'});
  assert.equal(streams.length,1);
  assert.notEqual(streams[0],raw);
  function reader(fragment, final){
    const peer=peers.at(-1), turn={id:'speech',role:'assistant'};
    peer.emit({type:'turn.created',turn});
    const frame=new Float32Array(2048).fill(.1);
    capture.onaudioprocess({inputBuffer:{getChannelData:()=>frame},
      outputBuffer:{getChannelData:()=>new Float32Array(2048)}});
    peer.emit({type:'output_transcript.added',item:{text:fragment}});
    peer.emit({type:'turn.done',turn:{...turn,transcript:final}});
    for(let i=0;i<5;i++)capture.onaudioprocess({inputBuffer:{getChannelData:()=>new Float32Array(2048)},
      outputBuffer:{getChannelData:()=>new Float32Array(2048)}});
  }
  return {pc, ui, jobs, players, send, reader, peers, read:dc.evaRead};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));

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
