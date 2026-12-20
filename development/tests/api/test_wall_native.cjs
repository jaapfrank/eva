const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const src=fs.readFileSync(path.resolve(__dirname,'../../../src/eva/adapters/api/dashboard_static/eva-voice.js'),'utf8');

test('Android keeps the original opening for one sender and binds the same samples to the speaker',async()=>{
  for (const tap of [false,true]) {
    const commands=[], sent=[], heard=[], checks=[];
    const port={postMessage:s=>commands.push(s)};
    let listen, opened, count=0;
    const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener:(name,fn)=>{listen=fn;}};
    window.top=window;
    class AudioContext {
      constructor(){count++;}
      currentTime=0;
      async resume(){}
      async close(){count--;}
      createMediaStreamDestination(){return {stream:{getTracks:()=>[]}};}
      createBuffer(_,len){const floats=new Float32Array(len);return {getChannelData:()=>floats,duration:len/16000};}
      createBufferSource(){return {playbackRate:{},connect(){},start(){sent.push(...this.buffer.getChannelData().map(x=>x*32768));}};}
    }
    vm.runInNewContext(src,{window,location:{pathname:'/wand'},AudioContext,atob,btoa,AbortController,setTimeout,clearTimeout,
      fetch:(url,opts)=>{checks.push([url,JSON.parse(opts.body)]);return Promise.resolve({});}});
    const native=window.evaNativeMic;
    const start=()=>{opened=native.open(()=>assert.fail(),tap?null:'fixture');};
    native.arm(start,()=>{});
    listen({source:{},ports:[port],data:'eva-wall-mic-v1'});
    assert.deepEqual(commands,[]);
    listen({source:null,ports:[port],data:'eva-wall-mic-v1'});
    const send=data=>port.onmessage({data});
    assert.equal(native.wakeHeaders()['X-Eva-Wall-Wake'],undefined);
    send('ready');
    assert.equal(native.wakeHeaders()['X-Eva-Wall-Wake'],'android-audiorecord');
    assert.equal(count,0);
    if (tap) start(); else send('wake');
    const pcm=Int16Array.from({length:1920},(_,i)=>1234-i);
    for(const chunk of [pcm.slice(0,960),pcm.slice(960)]) send(':'+Buffer.from(chunk.buffer).toString('base64'));
    assert.equal(sent.length,0);
    assert.equal(checks.length,tap?0:1);
    opened.start({feed:f=>heard.push(...f)});
    assert.deepEqual(heard,Array.from(pcm));
    assert.deepEqual(sent,heard);
    native.finish();
    assert.equal(count,0);
    assert.deepEqual(commands,['arm','talk','ack','ack','stop']);
    send('wake');
    assert.equal(count,0);
  }
});

test('native direct audio and the reader share one output, never the microphone',async()=>{
  const speakers=[],gains=[],links=new Map(),output={};
  function node() {
    return {connect(to){links.set(this,to);if(to===output)speakers.push(this);},disconnect(){links.delete(this);}};
  }
  class AudioContext {
    state='running';destination=output;
    async resume(){} async close(){}
    createMediaStreamDestination(){return {stream:{getTracks:()=>[]}};}
    createGain(){const n={...node(),gain:{value:1}};gains.push(n);return n;}
    createMediaStreamSource(stream){return stream;}
    createMediaElementSource(audio){return audio;}
    createDynamicsCompressor(){return {...node(),threshold:{},knee:{},ratio:{},attack:{},release:{}};}
    createWaveShaper(){return node();}
  }
  const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener(){}};
  window.top=window;
  vm.runInNewContext(src,{window,location:{pathname:'/wand'},AudioContext,AbortController,setTimeout,clearTimeout});
  const stop=new AbortController(),native=window.evaNativeMic,remote=node(),file=node();
  const mic=native.open(()=>assert.fail());
  try {
    const bus=native.speaker(remote,stop.signal);
    bus.gate(true);
    assert.equal(gains[0].gain.value,1);
    const detach=bus.read(file);
    bus.gate(true);
    assert.equal(gains[0].gain.value,0);
    assert.equal(links.get(file),links.get(links.get(remote)));
    assert.equal(speakers.length,1);
    assert.ok(![...links.values()].includes(mic.stream));
    detach();
    assert.ok(!links.has(file));
    bus.gate(true);
    assert.equal(gains[0].gain.value,1);
    stop.abort();
    assert.equal(links.size,0);
  } finally {native.finish();}
});

test('the family calendar labels the last included date even through DST',()=>{
  const window={};
  vm.runInNewContext(src,{window});
  assert.equal(window.evaCalendarSpan({date:'2027-03-26',end_exclusive:'2027-03-30'}),'2027-03-26 t/m 2027-03-29');
  assert.equal(window.evaCalendarSpan({date:'2027-03-26',end_exclusive:'2027-03-27'}),'2027-03-26');
});
