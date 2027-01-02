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
    assert.equal(commands.at(-1),'talk');
    assert.equal(count,tap ? 0 : 1);
    const pcm=Int16Array.from({length:1920},(_,i)=>1234-i);
    for(const chunk of [pcm.slice(0,960),pcm.slice(960)]) send(':'+Buffer.from(chunk.buffer).toString('base64'));
    assert.equal(sent.length,0);
    assert.equal(checks.length,tap?0:1);
    opened=await opened;
    assert.equal(count,1);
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

test('leaving during a tap or failing to open the audio clock closes the activated native input',async()=>{
  const dashboard=fs.readFileSync(path.resolve(__dirname,'../../../src/eva/adapters/api/wall_dashboard_html.py'),'utf8');
  const pause=dashboard.match(/window\.pauseEvaWallAudio = \(\) => \{[\s\S]*?\n  \};/)[0];
  for (const leave of [true,false]) {
    const commands=[];
    let listen, attempts=0;
    const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener:(_,fn)=>{listen=fn;}};
    window.top=window;
    class AudioContext {
      constructor(){attempts++;throw new Error('device unavailable');}
    }
    const sandbox=vm.createContext({window,location:{pathname:'/wand'},AudioContext,atob,btoa,AbortController,
      setTimeout,clearTimeout,wallLiveOpening:true,wallLiveSession:null,wallSuspended:false,
      stopWallLiveCall:()=>window.evaNativeMic.finish(),stopWakeWordSentinel:()=>window.evaNativeMic.stop()});
    vm.runInContext(src,sandbox);
    vm.runInContext(pause,sandbox);
    const port={postMessage:s=>commands.push(s)};
    listen({source:null,ports:[port],data:'eva-wall-mic-v1'});
    const opening=window.evaNativeMic.open(()=>assert.fail());
    assert.deepEqual(commands,['stop','talk']);
    port.onmessage({data:':'+Buffer.alloc(1920).toString('base64')});
    if (leave) {
      window.pauseEvaWallAudio();
      assert.equal(commands.at(-1),'stop');
      assert.equal(await opening,null);
      assert.equal(attempts,0);
    } else {
      await assert.rejects(opening,/device unavailable/);
      assert.equal(attempts,1);
    }
    assert.deepEqual(commands,['stop','talk','ack','stop']);
  }
});

test('a bound opening is decoded once before session.started and claimed only while still current',async()=>{
  for (const change of ['none','resume','guest','close']) {
    let listen;
    const sent=[], requests=[];
    const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener:(_,fn)=>{listen=fn;}};
    window.top=window;
    class AudioContext {
      currentTime=0;
      async resume(){} async close(){}
      createMediaStreamDestination(){return {stream:{getTracks:()=>[]}};}
      createBuffer(_,len){const a=new Float32Array(len);return {getChannelData:()=>a,duration:len/16000};}
      createBufferSource(){return {playbackRate:{},connect(){},start(){sent.push(this.buffer.duration);}};}
    }
    window.AudioContext=AudioContext;
    vm.runInNewContext(src,{window,location:{pathname:'/wand'},AudioContext,atob,btoa,AbortController,setTimeout,clearTimeout,
      fetch:async (url,opts)=>{
        const body=JSON.parse(opts.body);
        requests.push([url.split('/').pop(),body]);
        return {ok:true,json:async()=>({turn_id:body.turn_id,matched:true,utterance:'is de kaart klaar',
          match:{status:'household_voice_candidate'},task_miss:true,text:null})};
      }});
    const port={postMessage(){}};
    listen({source:null,ports:[port],data:'eva-wall-mic-v1'});
    const mic=await window.evaNativeMic.open(()=>assert.fail());
    const push=pcm=>port.onmessage({data:':'+Buffer.from(pcm.buffer).toString('base64')});
    const pc={ontrack(){},addEventListener(){}};
    const speakerMon=window.createEvaLiveSpeakerMonitor(mic.stream,{ctx:mic.ctx,sharedFrames:true,wallMonitor:true,
      onPreviewReady:()=>pc.evaPreviewReady?.()});
    const sess={pc,speakerMon,sessionId:'mic'};
    const dc={readyState:'open',addEventListener(){},onmessage:m=>{
      const ev=JSON.parse(m.data);
      window.evaWallSpeakerEvent(sess,ev);
      if (ev.type==='session.started') mic.start(speakerMon);
    }};
    const ready=()=>dc.onmessage({data:JSON.stringify({type:'session.started'})});
    const settle=()=>new Promise(resolve=>setImmediate(resolve));
    const speech=Int16Array.from({length:960},(_,i)=>2000*Math.sin(i*Math.PI/10));
    try {
      for (let i=0;i<10;i++) push(speech);
      for (let i=0;i<4;i++) push(new Int16Array(960));
      window.evaBindCoreVoice(pc,dc,{protocol:'codex_v3',media:'input',session_id:'mic',turn_token:'opaque',
        task_audio:true,direct_dialogue:true,display_audio:true,display_pcm:true,stream_preview:true},null,
        ()=>speakerMon.previewPcm());
      pc.evaPrepareOpening(mic,speakerMon);
      await settle();
      assert.equal(sent.length,0);
      assert.deepEqual(requests.map(([name])=>name),['prepare-audio']);
      const clip=requests[0][1];
      assert.equal(clip.offset,0);
      assert.equal(clip.final,true);
      assert.deepEqual(Buffer.from(clip.pcm,'base64'),Buffer.concat([
        ...Array(10).fill(Buffer.from(speech.buffer)),Buffer.alloc(4*1920)]));
      if (change==='resume') push(speech);
      if (change==='guest') window.evaWallPrivate=true;
      if (change==='close') pc.evaCloseCore();
      ready();
      ready();
      await settle();
      assert.deepEqual(requests.map(([name])=>name),change==='none'
        ? ['prepare-audio','voice-check','turn'] : ['prepare-audio']);
      if (change==='none') {
        assert.equal(requests[1][1].speaker_turn,'mic:'+clip.turn_id);
        assert.equal(requests[1][1].audio_pcm_b64,clip.pcm);
        assert.equal(requests[2][1].turn_id,clip.turn_id);
        assert.equal(requests[2][1].transcript,undefined);
      }
    } finally {pc.evaCloseCore?.();speakerMon.stop();window.evaNativeMic.finish();}
  }
});

test('both native providers preserve the opening and send AEC output using the shared speaker reference',async()=>{
  const dashboard=fs.readFileSync(path.resolve(__dirname,'../../../src/eva/adapters/api/wall_dashboard_html.py'),'utf8');
  const setup=dashboard.match(/let pc, dc, echoReady;([\s\S]*?)window\.prepareEvaSpeechAudio\?\.\(\);/)[0];
  for (const gemini of [false,true]) {
    const sent=[],heard=[],outputs=[],stats={};
    let listen,worker,tap;
    const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener:(_,fn)=>{listen=fn;},
      evaGeminiChannel:()=>({})};
    window.top=window;
    const node=()=>({connect(){},disconnect(){}});
    class AudioContext {
      currentTime=0;
      sampleRate=48000;
      destination={};
      async resume(){} async close(){}
      createMediaStreamDestination(){return {stream:{getTracks:()=>[]}};}
      createMediaStreamSource(){return node();}
      createMediaElementSource(){return node();}
      createGain(){return {...node(),gain:{}};}
      createDynamicsCompressor(){return {...node(),threshold:{},knee:{},ratio:{},attack:{},release:{}};}
      createWaveShaper(){return {...node(),connect:to=>outputs.push(to)};}
      createAnalyser(){return tap={...node(),getFloatTimeDomainData:frame=>frame.fill(.25)};}
      createBuffer(_,len,rate){const a=new Float32Array(len);return {getChannelData:()=>a,duration:len/rate};}
      createBufferSource(){return {...node(),playbackRate:{},start(){sent.push(...this.buffer.getChannelData().map(x=>x*32768));}};}
    }
    class Worker {
      constructor(){worker=this;}
      terminate(){this.terminated=true;}
      postMessage({pcm,reference}){
        assert.equal(reference.length,pcm.length);
        assert.ok(reference.every(x=>x===.25));
        this.onmessage({data:pcm.map(x=>x-500)});
      }
    }
    const context=vm.createContext({window,location:{pathname:'/wand'},AudioContext,Worker,Int16Array,
      atob,btoa,AbortController,setTimeout,clearTimeout,gemini,
      RTCPeerConnection:class {evaLiveStats=stats;createDataChannel(){return {};}}});
    vm.runInContext(src,context);
    const port={postMessage(){}};
    listen({source:null,ports:[port],data:'eva-wall-mic-v1'});
    const push=pcm=>port.onmessage({data:':'+Buffer.from(pcm.buffer).toString('base64')});
    const native=window.evaNativeMic,stop=new AbortController();
    const mic=context.nativeInput=await native.open(()=>assert.fail());
    try {
      const ready=vm.runInContext('(()=>{'+setup+'return echoReady;} catch(e){throw e;}})()',context);
      assert.ok(worker,gemini?'Gemini':'Codex');
      const opening=Int16Array.from({length:960},(_,i)=>1000-i);
      push(opening);
      worker.onmessage({data:'ready'});
      assert.equal(await ready,true);
      native.speaker({},stop.signal);
      assert.deepEqual(outputs,[mic.ctx.destination,tap]);
      mic.start({feed:f=>heard.push(...f)});
      push(new Int16Array(960).fill(700));
      assert.deepEqual(sent,[...opening,...Array(960).fill(200)]);
      assert.deepEqual(heard,sent);
      assert.equal(stats.aec_frames,6);
    } finally {stop.abort();native.finish();}
    assert.equal(worker.terminated,true);
    worker.onmessage({data:new Int16Array(960)});
    assert.equal(stats.aec_frames,6);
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
  const mic=await native.open(()=>assert.fail());
  try {
    const bus=native.speaker(remote,stop.signal);
    bus.gate(true);
    assert.equal(gains[0].gain.value,1);
    const detach=bus.read(file);
    bus.gate(true);
    assert.equal(gains[0].gain.value,0);
    assert.equal(links.get(file),links.get(links.get(remote)));
    assert.equal(speakers.length,1);
    const curve=speakers[0].curve;
    assert.equal(curve[1536],0.5); // ordinary speech passes the peak limiter at unity
    assert.ok(Math.abs(Math.max(...curve)-0.95)<1e-6);
    assert.ok(Math.abs(Math.min(...curve)+0.95)<1e-6);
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

test('native RTP keeps the microphone open through playback and the opening backlog',async()=>{
  let listen;
  const sent=[], heard=[], starts=[];
  const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener:(name,fn)=>{listen=fn;}};
  window.top=window;
  class AudioContext {
    currentTime=0;
    async resume(){} async close(){}
    createMediaStreamDestination(){return {stream:{getTracks:()=>[]}};}
    createBuffer(_,len,rate){const a=new Float32Array(len);return {getChannelData:()=>a,duration:len/rate};}
    createBufferSource(){return {playbackRate:{},connect(){},start(at){if(this.buffer.duration===.06)starts.push(at);if(this.buffer.duration===.06)sent.push(Math.round(this.buffer.getChannelData()[0]*32768));},stop(){},disconnect(){}};}
  }
  let pending;
  const schedule=(fn,ms)=>{if(!ms)return setImmediate(fn);if(ms<4000)pending=fn;return 1;};
  vm.runInNewContext(src,{window,location:{pathname:'/wand'},AudioContext,atob,btoa,AbortController,setTimeout:schedule,clearTimeout(){}});
  const port={postMessage(){}};
  listen({source:null,ports:[port],data:'eva-wall-mic-v1'});
  const push=n=>port.onmessage({data:':'+Buffer.from(new Int16Array(960).fill(n).buffer).toString('base64')});
  const mic=await window.evaNativeMic.open(()=>assert.fail()), ctx=mic.ctx;
  mic.start({feed:f=>heard.push(f[0])});
  push(100);
  ctx.currentTime=.068;
  push(100);
  assert.equal(starts[1],starts[0]+.06);
  for(let i=0;i<10;i++)push(100);
  assert.equal(heard.length, 36);
  assert.ok(sent.length < 12);
  const player=window.evaBrowserPcm({context:ctx});
  player.append(new Uint8Array(3840));
  ctx.currentTime=.12;push(200);
  ctx.currentTime=.31;push(250);
  ctx.currentTime=.48;push(300);
  for(let i=0;i<20 && sent.length<15;i++){ctx.currentTime+=.06;pending();}
  assert.deepEqual(sent,[...Array(12).fill(100),200,250,300]);
  assert.deepEqual(heard,sent.flatMap(x=>[x,x,x]));
  player.disconnect();
  window.evaNativeMic.finish();
});

test('WebRTC AEC3 suppresses a delayed speaker copy and keeps simultaneous near speech',async()=>{
  const dir=path.dirname(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-voice.js'));
  const api={},bytes=fs.readFileSync(path.join(dir,'eva-webrtc-aec3.wasm'));
  const ready=new Promise(resolve=>{api.postMessage=resolve;});
  vm.runInNewContext(fs.readFileSync(path.join(dir,'eva-webrtc-aec3.js'),'utf8'),{
    self:api,fetch:async()=>({ok:true,arrayBuffer:async()=>bytes})
  });
  assert.equal(await ready,'ready');
  const played=new Float32Array(16000*6), near=new Float32Array(played.length);
  let seed=437;
  function noise(){seed=(Math.imul(seed,1664525)+1013904223)>>>0;return seed/2147483648-1;}
  for(let i=1;i<played.length;i++) {
    played[i]=played[i-1]*.83+noise()*.13;
    if(i>64000) near[i]=near[i-1]*.8+noise()*.1;
  }
  let echoPower=0, residual=0, speech=0, received=0;
  api.postMessage=()=>{};
  for(let i=0;i<played.length;i+=960){
    const pcm=Int16Array.from(near.subarray(i,i+960),(v,j)=>(v+.25*(played[i+j-1920]||0))*32768);
    const power=()=>pcm.reduce((s,x)=>s+x*x,0);
    if(i>=32000 && i<62000) echoPower+=power();
    if(i>=72000) speech+=power();
    api.onmessage({data:{pcm,reference:played.subarray(i,i+960)}});
    if(i>=32000 && i<62000) residual+=power();
    if(i>=72000) received+=power();
  }
  assert.ok(residual<echoPower*.05);
  assert.ok(received>speech*.3);
});

test('the opening catches up during queued silence without dropping soft speech or its lead-in',async()=>{
  let listen, pending;
  const sent=[], heard=[];
  const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener:(name,fn)=>{listen=fn;}};
  window.top=window;
  class AudioContext {
    currentTime=0;
    async resume(){} async close(){}
    createMediaStreamDestination(){return {stream:{getTracks:()=>[]}};}
    createBuffer(_,len,rate){const a=new Float32Array(len);return {getChannelData:()=>a,duration:len/rate};}
    createBufferSource(){return {playbackRate:{},connect(){},start(){sent.push(this.buffer.getChannelData()[0]*32768);},disconnect(){}};}
  }
  const schedule=(fn,ms)=>{if(!ms)return setImmediate(fn);if(ms<4000)pending=fn;return 1;};
  vm.runInNewContext(src,{window,location:{pathname:'/wand'},AudioContext,atob,btoa,AbortController,setTimeout:schedule,clearTimeout(){}});
  const port={postMessage(){}};
  listen({source:null,ports:[port],data:'eva-wall-mic-v1'});
  const mic=await window.evaNativeMic.open(()=>assert.fail()), ctx=mic.ctx;
  const values=[...Array(20).fill(0),16,280,-18,...Array(30).fill(0),33,312];
  for (const v of values) port.onmessage({data:':'+Buffer.from(new Int16Array(960).fill(v).buffer).toString('base64')});
  mic.start({feed:f=>heard.push(f[0])});
  assert.equal(heard.at(-1),312);
  assert.ok(sent.length<heard.length/3);
  mic.start({feed:()=>assert.fail('duplicate startup')});
  for(let i=0;i<values.length;i++){ctx.currentTime+=.06;pending?.();}
  assert.deepEqual(sent.filter(Boolean),values.filter(Boolean));
  assert.deepEqual(heard,sent.flatMap(x=>[x,x,x]));
  assert.ok(sent.indexOf(16)>=3 && sent.indexOf(16)<=4);
  assert.ok(sent.indexOf(33)-sent.indexOf(-18)>=14);
  assert.ok(values.length-sent.length>=24);
  const old=sent.length;
  for(let i=0;i<18;i++)port.onmessage({data:':'+Buffer.alloc(1920).toString('base64')});
  for(let i=0;i<20;i++){ctx.currentTime+=.06;pending?.();}
  assert.ok(sent.length-old<=16);
  window.evaNativeMic.finish();
});

test('only similar queued speech overlaps on the sender and the speaker check retains every sample',async()=>{
  let listen, pending;
  const heard=[],sent=[];
  const window={EvaDisplayNative:{hasWallMicrophone:()=>true},addEventListener:(_,fn)=>{listen=fn;}};
  window.top=window;
  class AudioContext {
    currentTime=0;
    async resume(){} async close(){}
    createMediaStreamDestination(){return {stream:{getTracks:()=>[]}};}
    createBuffer(_,len,rate){const a=new Float32Array(len);return {getChannelData:()=>a,duration:len/rate};}
    createBufferSource(){return {playbackRate:{},connect(){},disconnect(){},start(at,_,duration){
      const samples=this.buffer.getChannelData();
      sent.push({at,duration,rate:this.playbackRate.value,samples});
    }};}
  }
  vm.runInNewContext(src,{window,location:{pathname:'/wand'},AudioContext,atob,btoa,AbortController,
    setTimeout(fn,ms){if(!ms)return setImmediate(fn);if(ms<4000)pending=fn;return 1;},clearTimeout(){}});
  const port={postMessage(){}};
  listen({source:null,ports:[port],data:'eva-wall-mic-v1'});
  const native=window.evaNativeMic, mic=await native.open(()=>assert.fail());
  const vowel=Int16Array.from({length:960},(_,i)=>2000*Math.sin(i*Math.PI/40));
  const click=new Int16Array(960);
  click[421]=2500;
  const input=[click,...Array(20).fill(vowel)];
  for(const frame of input) port.onmessage({data:':'+Buffer.from(frame.buffer).toString('base64')});
  mic.start({feed:f=>heard.push(...f)});
  for(let i=0;i<50 && sent.length<input.length;i++){mic.ctx.currentTime+=.02;pending?.();}
  assert.deepEqual(heard,input.flatMap(x=>Array.from(x)));
  assert.equal(sent.length,input.length);
  assert.equal(sent[0].duration,.06);
  assert.equal(sent[0].samples[421]*32768,2500);
  assert.ok(sent[1].duration<.045);
  assert.deepEqual(Array.from(sent[1].samples.slice(0,640),x=>Math.round(x*32768)),Array.from(vowel.slice(0,640)));
  assert.ok(Math.abs(sent[2].at-sent[1].at-sent[1].duration/sent[1].rate)<1e-6);
  assert.equal(sent.at(-1).duration,.06);
  assert.equal(sent.at(-1).rate,1);
  native.finish();
});

test('wall speech buffers once and never adds another startup delay for a late packet',()=>{
  const window={}, times=[], values=[];
  vm.runInNewContext(src,{window, location:{pathname:'/wand'}, atob,btoa,AbortController,setTimeout,clearTimeout});
  const ctx={
    currentTime:0, sampleRate:48000,
    createBuffer(_,len,rate){const a=new Float32Array(len);return {getChannelData:()=>a,duration:len/rate};},
    createBufferSource(){return {connect(){},start(t){times.push(t);values.push(this.buffer.getChannelData()[0]);},
      stop(){},disconnect(){}};}
  };
  const player=window.evaBrowserPcm({context:ctx});
  const samples=new Int16Array(1922); samples[2]=16384;
  const bytes=new Uint8Array(samples.buffer,4,3840);
  player.append(bytes);
  ctx.currentTime=.165;player.append(bytes);
  ctx.currentTime=.246;player.append(bytes);
  ctx.currentTime=.250;player.append(bytes);
  assert.deepEqual(values,[.5,.5,.5,.5]);
  assert.equal(times[0],.085);
  assert.equal(times[1],.165);
  assert.ok(times[2]>=.246 && times[2]<.25);
  assert.equal(times[3],times[2]+.08);
  player.disconnect();
});
