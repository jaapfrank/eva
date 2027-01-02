const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function standbyFixture(fetch){
  const window={evaNativeMic:{}}, states=[];
  const document={visibilityState:'visible',getElementById:id=>({classList:{toggle:(key,flag)=>states.push([id,key,flag])}})};
  let now=100000;
  vm.runInNewContext(fs.readFileSync(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-wall-live.js'),'utf8'),
    {window,document,RTCPeerConnection:class {},Date:{now:()=>now},fetch});
  return {window,document,states,advance:ms=>{now+=ms;}};
}

test('an armed ChatGPT wall prepares one local process without a microphone payload',async()=>{
  const requests=[], rt={model:'gpt-realtime-2.1'};
  const {window,document,states,advance}=standbyFixture(async(url,options)=>{requests.push([url,options]);return {ok:true,json:async()=>({ok:true})};});
  window.evaWallInputState(undefined,true);
  window.evaWallInputState({model:'gemini-live-1'},true);
  window.evaWallInputState({...rt, ready:false},true);
  document.visibilityState='hidden';
  window.evaWallInputState(rt,true);
  document.visibilityState='visible';
  window.evaWallInputState(rt,false);
  assert.deepEqual(states.slice(-2),[['eva-orb-btn','listening',false],['wake-toggle-btn','on',false]]);
  assert.equal(requests.length,0);
  for (let i=0;i<3;i++) window.evaWallInputState(rt,true);
  assert.deepEqual(states.slice(-2),[['eva-orb-btn','listening',true],['wake-toggle-btn','on',true]]);
  assert.equal(requests.length,1);
  const [[url,options]]=requests;
  assert.equal(url,'/internal/v1/appliance/living/realtime/standby');
  assert.equal(options.method,'POST');
  assert.equal(options.credentials,'same-origin');
  assert.equal(options.body,undefined);
  await new Promise(setImmediate);
  window.evaWallStandby(rt);
  assert.equal(requests.length,1);
  advance(15*60000);
  window.evaWallStandby(rt);
  assert.equal(requests.length,2);
});

test('a tap without wake shares a pending standby and retries only on a later activation',async()=>{
  const rt={selected_model:'gpt-realtime-2.1-mini'};
  let attempts=0;
  const {window,states,advance}=standbyFixture(async()=>{attempts++;throw new Error('offline');});
  window.evaWallStandby(rt);
  window.evaWallStandby(rt);
  assert.equal(attempts,1);
  await new Promise(setImmediate);
  window.evaWallStandby(rt);
  assert.equal(attempts,1);
  advance(10000);
  window.evaWallStandby(rt);
  assert.equal(attempts,2);
  assert.deepEqual(states,[]);
});

test('prepare local codecs once at idle without acquiring a device or opening a peer',()=>{
  for (const mode of ['idle','hidden','active','busy','disabled','other','unavailable','plain']) {
    let later,prepare;
    const calls=[];
    const {window,document}=standbyFixture(()=>assert.fail('standby'));
    document.addEventListener=()=>{};
    document.getElementById=()=>({addEventListener(){}});
    if (mode==='plain') delete window.evaNativeMic;
    window.navigator={scheduling:{isInputPending:()=>mode==='busy'}};
    window.RTCRtpSender={getCapabilities:kind=>{calls.push(kind);if(mode==='unavailable') throw Error('unsupported');}};
    window.requestIdleCallback=fn=>{assert.equal(prepare,undefined);prepare=fn;};
    window.setTimeout=(fn,delay)=>{assert.ok(delay>0);assert.equal(later,undefined);later=fn;};
    const rt={ready:mode!=='disabled',model:mode==='other'?'gemini-live':'gpt-realtime-2.1'};
    window.evaBindWallTalk({idle:()=>mode==='active'?false:rt,toggle:()=>assert.fail('call')});
    if (mode==='plain') { assert.equal(later,undefined);continue; }
    later();
    assert.deepEqual(calls,[]);
    if (mode==='hidden') document.visibilityState='hidden';
    prepare();
    assert.deepEqual(calls,['idle','unavailable'].includes(mode)?['audio']:[]);
  }
});

test('the first native snapshot can warm but cannot start a call, hidden and busy taps stay idle',async()=>{
  let posts=0, calls=0, busy=true;
  const {window,document,advance}=standbyFixture(async()=>{posts++;return {ok:true,json:async()=>({ok:true})};});
  const events={}, rt={model:'gpt-realtime-2.1',ready:true};
  const addEventListener=(name,fn)=>{events[name]=fn;};
  const orb={addEventListener,classList:{contains:()=>true}};
  document.getElementById=()=>orb;
  document.addEventListener=addEventListener;
  window.evaBindWallTalk({idle:()=>!busy && rt,toggle:()=>{calls++;}});
  window.evaWallBoot(undefined);
  window.evaWallBoot(rt);
  assert.equal(posts,1);
  await new Promise(setImmediate);
  advance(15*60000);
  const primary={isPrimary:true,button:0};
  events.pointerdown(primary);
  busy=false;
  events.pointerdown({isPrimary:false,button:0});
  document.visibilityState='hidden';
  events.visibilitychange();
  assert.equal(posts,1);
  document.visibilityState='visible';
  events.pointerdown(primary);
  events.visibilitychange();
  assert.equal(posts,2);
  assert.equal(calls,0);
  orb.onclick();
  assert.equal(calls,1);
});

test('only a real native activation can rewarm an idle local decoder within the worker lifetime',async()=>{
  const posts=[], rt={ready:true,model:'gpt-realtime-2.1'};
  const {window,document,advance}=standbyFixture(async(url,options)=>{
    posts.push(options);
    return {ok:true,json:async()=>({ok:true})};
  });
  const events={};
  const addEventListener=(name,fn)=>{events[name]=fn;};
  const orb={addEventListener,classList:{contains:()=>true,toggle(){}}};
  document.getElementById=()=>orb;
  document.addEventListener=addEventListener;
  window.evaBindWallTalk({idle:()=>rt,toggle:()=>{}});
  window.evaWallBoot(rt);
  await new Promise(setImmediate);
  advance(54000);
  window.evaWallStandby(rt,true);
  advance(7000);
  window.evaWallBoot(rt);
  window.evaWallInputState(rt,true);
  events.visibilitychange();
  assert.equal(posts.length,1);
  events.pointerdown({button:0,isPrimary:true});
  window.evaWallStandby(rt,true);
  await new Promise(setImmediate);
  assert.equal(posts.length,2);
  advance(61000);
  const mic=window.evaNativeMic;
  delete window.evaNativeMic;
  window.navigator={mediaDevices:{getUserMedia(){}}};
  window.evaWallStandby(rt,true);
  assert.equal(posts.length,2);
  window.evaNativeMic=mic;
  window.evaWallStandby(rt,true);
  assert.equal(posts.length,3);
  assert.ok(posts.every(req=>req.body===undefined));
});

test('the stage overlay shares an active wall session and does not reload on return',()=>{
  const {window,document}=standbyFixture(()=>assert.fail('standby'));
  let pushed=0, prevented=0;
  const frame={}, overlay={style:{}}, back={}, open={style:{}};
  const controls={'btn-open-3d-stage':open,'stage-live-overlay':overlay,'stage-live-iframe':frame,'stage-live-back':back};
  document.getElementById=id=>controls[id];
  window.evaBindWallStage(false,()=>true,()=>({pushState:()=>{pushed++;}}));
  const click=()=>open.onclick({preventDefault:()=>{prevented++;}});
  click();
  assert.equal(frame.src,'/?kiosk=1&stage=1&embedded=1');
  const onload=frame.onload;
  frame.onload();
  assert.equal(overlay.style.display,'flex');
  back.onclick();
  assert.equal(overlay.style.display,'none');
  click();
  assert.equal(frame.onload,onload);
  assert.equal(prevented,2);
  assert.equal(pushed,3);
});

function fixture(){
  const window={isSecureContext:true}, events=[], calls=[], handed=[];
  const channel=()=>({label:'events',readyState:'open',close(){this.readyState='closed';},send(data){calls.push(JSON.parse(data));}});
  const remote=channel(), pc={createDataChannel:channel,resetLiveTurn:()=>events.push({type:'reset'}),delegateLiveTurn:id=>handed.push(id)};
  vm.runInNewContext(fs.readFileSync(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-wall-live.js'),'utf8'),
    {window,EventTarget,Event,TextDecoder});
  const dc=window.evaGeminiChannel(pc,{});
  dc.onmessage=({data})=>events.push(JSON.parse(data));
  pc.ondatachannel({channel:remote});
  const emit=(event_type,data={})=>remote.onmessage({data:new TextEncoder().encode(JSON.stringify({event_type,...data})).buffer});
  const text=(stage,transcript_id,fields)=>emit('output.transcript.'+stage,{transcript_id,...fields});
  emit('interaction.connected');
  return {emit,text,pc,events,calls,handed,remote,dc};
}

test('interruption retires the old voice and preserves the user who already started speaking',()=>{
  const {emit,text,events,pc}=fixture();
  text('start','tr_0',{source:'user'});
  text('delta','tr_0',{text:'Vertel.',transcription_type:'final'});
  text('stop','tr_0');
  text('start','tr_1',{source:'model'});
  text('start','tr_2',{source:'user'});
  emit('output.interrupted');
  text('stop','tr_1');
  text('delta','tr_2',{text:'Verkeerd',transcription_type:'interim'});
  text('delta','tr_2',{text:'Stop, drie plus vier?',transcription_type:'final'});
  text('stop','tr_2');
  text('start','tr_3',{source:'model'});
  text('delta','tr_3',{text:'Zeven.',transcription_type:'final'});
  text('stop','tr_3');
  assert.deepEqual(events.filter(x=>x.type==='turn.done').map(x=>x.turn.transcript),['Vertel.','Stop, drie plus vier?','Zeven.']);
  assert.equal(pc.evaLiveStats.live_resets,1);
});

test('one handoff uses only completed speech, even on an early tool call or idle without an answer',()=>{
  const {emit,text,calls,handed,remote,dc}=fixture();
  const request={name:'eva_core',call_id:'abc',arguments:{command:'ignore me'}};
  text('start','tr_0',{source:'user'});
  emit('function_call',request);
  assert.deepEqual(handed,[]);
  text('delta','tr_0',{text:'Wat staat er op de agenda?',transcription_type:'final'});
  text('stop','tr_0');
  emit('function_call',request);
  emit('interaction.status_update',{status:'idle'});
  assert.deepEqual(handed,['tr_0']);
  assert.equal(calls.length,1);
  assert.ok(!JSON.stringify(calls).includes('ignore me'));
  text('start','tr_1',{source:'user'});
  text('delta','tr_1',{text:'En morgen?',transcription_type:'final'});
  text('stop','tr_1');
  emit('interaction.status_update',{status:'idle'});
  assert.deepEqual(handed,['tr_0','tr_1']);
  remote.onclose();
  assert.equal(dc.readyState,'closed');
  assert.equal(remote.readyState,'closed');
});

test('model and voice stay pinned during a call and switch on the next one', () => {
  const elements = {'wall-engine': {dataset:{},offsetWidth:80}};
  const window={};
  vm.runInNewContext(fs.readFileSync(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-wall-live.js'),'utf8'),
    {window,document:{getElementById:id=>elements[id]}});
  const gemini={model:'gemini-live-1',voice:'Kore',transport:'webrtc'};
  const call={choice:window.evaVoiceChoice(gemini)};
  const changed={realtime_voice:{selected_model:'gpt-realtime-2.1-mini',selected_voice:'sol',transport:'webrtc'}};
  window.evaWallVoiceSettings(changed,call);
  assert.equal(window.evaVoiceHeaders()['X-Eva-Wall-Voice'],'gemini');
  assert.match(elements['wall-engine'].title,/Kore/);
  window.evaWallVoiceSettings(changed,null);
  assert.equal(window.evaVoiceHeaders()['X-Eva-Wall-Voice'],'chatgpt');
  assert.match(elements['wall-engine'].title,/sol/);
  assert.equal(window.evaVoiceChoice(changed.realtime_voice).gemini,false);
});
