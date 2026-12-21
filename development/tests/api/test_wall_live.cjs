const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('one call owns one native stream, one final handoff, no replay after closure', async () => {
  let socket, closed=0, stopped=0;
  const events=[];
  class Socket {
    constructor(url) {
      socket=this;
      assert.equal(url,'wss://display.test/internal/v1/appliance/living/realtime/wall-live?client_id=display_ab');
      this.readyState=1;
      this.bufferedAmount=0;
    }
    receive(m){ this.onmessage({data:JSON.stringify(m)}); }
    close(){ closed++; }
    send(data){ assert.ok(data instanceof Int16Array); }
  }
  const window={};
  vm.runInNewContext(fs.readFileSync(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-wall-live.js'),'utf8'),
    {window,WebSocket:Socket,location:{host:'display.test',protocol:'https:'},AbortController,setTimeout,clearTimeout,EventTarget,Event});
  const track={stop(){stopped++;}};
  const stream={getTracks:()=>[track],getAudioTracks:()=>[track]};
  const pc=window.evaWallLiveTransport({createMediaStreamDestination:()=>({stream})},'display_ab',assert.fail);
  const dc=pc.channel, abort=new AbortController();
  const ready=pc.connect(abort.signal);
  socket.receive({type:'ready',backend:'gemini_live'});
  assert.equal((await ready).data.backend,'gemini_live');
  let ended=false;
  dc.addEventListener('close',()=>{ended=true;});
  pc.ontrack=()=>{};
  dc.onopen=()=>{};
  dc.onmessage=({data})=>events.push(JSON.parse(data));
  pc.activate();
  pc.feed(new Int16Array(960));
  const id='turn1';
  socket.receive({type:'input',id,text:'Hoe laat'});
  socket.receive({type:'input',id,text:' is het?'});
  const final={type:'final',id,text:'Hoe laat is het?',handoff:true};
  socket.receive(final);
  socket.receive(final);
  socket.receive({type:'pcm',id,blocks:[]});
  socket.receive({type:'end',id});
  assert.equal(events.filter(m=>m.handoff===true).length,1);
  assert.equal(events.at(-1).turn.transcript,final.text);
  abort.abort();
  dc.close();pc.close();
  assert.equal(ended,true);
  assert.equal(stopped,1);
  assert.equal(closed,1);
});

test('model and voice stay pinned during a call and switch on the next one', () => {
  const elements = {'wall-engine': {dataset:{},offsetWidth:80}};
  const window={};
  vm.runInNewContext(fs.readFileSync(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-wall-live.js'),'utf8'),
    {window,document:{getElementById:id=>elements[id]}});
  const gemini={model:'gemini-3.8-live',voice:'Kore',transport:'gemini_ws'};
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

test('Gemini browser audio uses the shared PCM player without Android or a second track', () => {
  const window={}, played=[], tracks=[];
  vm.runInNewContext(fs.readFileSync(require.resolve('../../../src/eva/adapters/api/dashboard_static/eva-voice.js'),'utf8'),
    {window,AbortController,setTimeout,clearTimeout,atob});
  const context={currentTime:0,
    createBuffer(){return {getChannelData:()=>new Float32Array(2),duration:0.01};},
    createBufferSource(){return {start(){played.push(this);},connect(){},stop(){},disconnect(){}};}
  };
  const pc={liveOutput:{context},ontrack:e=>tracks.push(e.track),addEventListener(){}};
  const dc={readyState:'open',onmessage(){},addEventListener(){},send(){}};
  window.evaBindCoreVoice(pc,dc,{protocol:'gemini_live',media:'input',direct_dialogue:true,
    session_id:'mic',turn_token:'opaque',display_audio:true,display_pcm:true});
  pc.ontrack({track:{kind:'audio',enabled:true}});
  const send=m=>dc.onmessage({data:JSON.stringify(m)});
  send({type:'session.started'});
  send({type:'turn.created',turn:{role:'user',id:'u1'}});
  send({type:'input_transcript.added',turn_id:'u1',delta:'Hoi'});
  send({type:'turn.created',turn:{role:'assistant',id:'a1'}});
  pc.liveAudio('a1',['AAAAAA=='],'u1','Hoi');
  assert.equal(tracks.length,1);
  assert.equal(tracks[0].enabled,true);
  assert.equal(played.length,1);
  pc.evaCloseCore();
});
